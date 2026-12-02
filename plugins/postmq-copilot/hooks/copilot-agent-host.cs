using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Pipes;
using System.Linq;
using System.Net.Http;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

// The Windows editor advertises AHP WebSockets over local named pipes. PowerShell
// keeps the endpoint registry in memory. Only the wake notice comes from stdin.
public static class PostMqCopilotAgentHost
{
    private const int Active = 0;
    private const int Unconfirmed = 1;
    private const int Archived = 2;
    // AHP 1.2.0 SessionStatus.IsArchived.
    private const int ArchivedStatus = 64;

    public static async Task<int> CheckOrQueue(string registry, string session, string directory, string notice)
    {
        using var document = JsonDocument.Parse(registry);
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(12));
        var cancellation = timeout.Token;
        foreach (var entry in document.RootElement.GetProperty("endpoints").EnumerateArray())
        {
            var endpoint = entry.GetProperty("endpoint");
            if (entry.GetProperty("type").GetString() != "editor" ||
                entry.GetProperty("protocolVersion").GetString() != "1.2.0" ||
                endpoint.GetProperty("type").GetString() != "socket")
                continue;
            const string prefix = @"\\.\pipe\vscode-agent-host-";
            var path = endpoint.GetProperty("path").GetString();
            if (path == null || !path.StartsWith(prefix, StringComparison.Ordinal))
                continue;

            using var handler = new SocketsHttpHandler { UseProxy = false, AllowAutoRedirect = false };
            handler.ConnectCallback = async (_, token) =>
            {
                var pipe = new NamedPipeClientStream(".", path.Substring(9),
                    PipeDirection.InOut, PipeOptions.Asynchronous);
                try
                {
                    await pipe.ConnectAsync(token);
                    return pipe;
                }
                catch
                {
                    pipe.Dispose();
                    throw;
                }
            };
            using var http = new HttpMessageInvoker(handler);
            using var socket = new ClientWebSocket();
            var capability = Uri.EscapeDataString(entry.GetProperty("connectionToken").GetString()!);
            using var connectTimeout = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
            connectTimeout.CancelAfter(TimeSpan.FromSeconds(2));
            try
            {
                await socket.ConnectAsync(new Uri("ws://localhost/?tkn=" + capability), http, connectTimeout.Token);
            }
            catch (Exception error) when (error is OperationCanceledException or WebSocketException or HttpRequestException)
            {
                // A stale registry entry must not prevent trying another editor.
                continue;
            }
            var root = "ahp-root://";
            var clientId = "postmq-" + Guid.NewGuid();
            var initialized = await Request(socket, 1, "initialize", new
            {
                channel = root,
                protocolVersions = new[] { "1.2.0" },
                clientId,
            }, cancellation);
            if (initialized.GetProperty("protocolVersion").GetString() != "1.2.0")
                continue;

            var list = await Request(socket, 2, "listSessions", new { channel = root }, cancellation);
            var matches = list.GetProperty("items").EnumerateArray().Where(item =>
                item.GetProperty("resource").GetString() == session &&
                item.GetProperty("provider").GetString() == "copilotcli").ToArray();
            if (matches.Length != 1)
                continue;
            // VS Code can remove an archived chat's worktree. Its exact session
            // identity can retire the worker, but queuing always needs the workspace.
            if (IsArchived(matches[0]))
                return Archived;
            if (!matches[0].GetProperty("workingDirectories").EnumerateArray().Any(uri =>
                    Uri.TryCreate(uri.GetString(), UriKind.Absolute, out var folder) && folder.IsFile &&
                    string.Equals(Path.GetFullPath(folder.LocalPath.TrimStart('/')).TrimEnd('\\'),
                        directory, StringComparison.OrdinalIgnoreCase)))
                continue;

            var result = await Request(socket, 3, "subscribe", new { channel = session }, cancellation);
            var state = result.GetProperty("snapshot").GetProperty("state");
            if (IsArchived(state))
                return Archived;
            var chat = state.GetProperty("defaultChat").GetString();
            if (string.IsNullOrEmpty(chat) || !chat.StartsWith("ahp-chat:", StringComparison.Ordinal))
                return Unconfirmed;
            var chatResult = await Request(socket, 4, "subscribe", new { channel = chat }, cancellation);
            var chatState = chatResult.GetProperty("snapshot").GetProperty("state");
            if (IsArchived(chatState))
                return Archived;
            if (notice == null)
                return Active;
            var queued = Guid.NewGuid().ToString();
            await Send(socket, new
            {
                jsonrpc = "2.0",
                method = "dispatchAction",
                @params = new
                {
                    channel = chat,
                    clientSeq = 1,
                    action = new
                    {
                        type = "chat/pendingMessageSet",
                        kind = "queued",
                        id = queued,
                        message = WakeMessage(chatState, notice),
                    },
                },
            }, cancellation);
            while (true)
            {
                var notification = await Read(socket, cancellation);
                if (!notification.TryGetProperty("method", out var method) || method.GetString() != "action" ||
                    !notification.TryGetProperty("params", out var args) ||
                    !args.TryGetProperty("channel", out var channel) || channel.GetString() != chat ||
                    !args.TryGetProperty("action", out var action) ||
                    !action.TryGetProperty("type", out var type))
                    continue;
                if (type.GetString() == "chat/pendingMessageSet" &&
                    action.TryGetProperty("id", out var id) && id.GetString() == queued &&
                    args.TryGetProperty("origin", out var origin) && origin.ValueKind == JsonValueKind.Object &&
                    origin.TryGetProperty("clientId", out var sender) && sender.GetString() == clientId &&
                    origin.TryGetProperty("clientSeq", out var sequence) && sequence.GetInt32() == 1)
                    return args.TryGetProperty("rejectionReason", out _) ? Unconfirmed : Active;
                if (type.GetString() == "chat/turnStarted" &&
                    action.TryGetProperty("queuedMessageId", out var started) && started.GetString() == queued)
                    return Active;
            }
        }
        return Unconfirmed;
    }

    internal static Dictionary<string, object> WakeMessage(JsonElement chatState, string notice)
    {
        var wake = new Dictionary<string, object>
        {
            ["text"] = notice,
            ["origin"] = new { kind = "systemNotification" },
        };
        if (!chatState.TryGetProperty("activeTurn", out var turn) || turn.ValueKind != JsonValueKind.Object)
        {
            if (!chatState.TryGetProperty("turns", out var turns) || turns.ValueKind != JsonValueKind.Array ||
                turns.GetArrayLength() == 0)
                return wake;
            turn = turns[turns.GetArrayLength() - 1];
        }
        // An omitted agent means the default agent, so preserve the routing of the turn we follow.
        // Draft selections, attachments and provider metadata belong to the user composing that turn.
        if (turn.ValueKind == JsonValueKind.Object && turn.TryGetProperty("message", out var previous) &&
            previous.ValueKind == JsonValueKind.Object)
        {
            foreach (var field in new[] { "agent", "model" })
            {
                if (previous.TryGetProperty(field, out var value) && value.ValueKind == JsonValueKind.Object)
                    wake[field] = value;
            }
        }
        return wake;
    }

    private static bool IsArchived(JsonElement state) =>
        state.TryGetProperty("status", out var status) && status.TryGetInt32(out var flags) &&
        (flags & ArchivedStatus) != 0;

    private static async Task<JsonElement> Request(ClientWebSocket socket, int id, string method,
        object parameters, CancellationToken token)
    {
        await Send(socket, new { jsonrpc = "2.0", id, method, @params = parameters }, token);
        while (true)
        {
            var reply = await Read(socket, token);
            if (reply.TryGetProperty("id", out var responseId) &&
                responseId.ValueKind == JsonValueKind.Number && responseId.GetInt32() == id)
                return reply.GetProperty("result");
        }
    }

    private static Task Send(ClientWebSocket socket, object message, CancellationToken token) =>
        socket.SendAsync(new ArraySegment<byte>(JsonSerializer.SerializeToUtf8Bytes(message)),
            WebSocketMessageType.Text, true, token);

    private static async Task<JsonElement> Read(ClientWebSocket socket, CancellationToken token)
    {
        var buffer = new byte[8192];
        using var data = new MemoryStream();
        WebSocketReceiveResult frame;
        do
        {
            frame = await socket.ReceiveAsync(new ArraySegment<byte>(buffer), token);
            if (frame.MessageType != WebSocketMessageType.Text || data.Length + frame.Count > 16 * 1024 * 1024)
                throw new IOException("Unexpected VS Code Agent Host frame.");
            data.Write(buffer, 0, frame.Count);
        } while (!frame.EndOfMessage);
        using var document = JsonDocument.Parse(data.ToArray());
        return document.RootElement.Clone();
    }
}
