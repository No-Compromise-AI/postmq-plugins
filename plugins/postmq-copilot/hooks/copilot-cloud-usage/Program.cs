using System.Text.Json;
using Microsoft.Copilot;
using Microsoft.Copilot.Rpc;

// Keep this adapter limited to reading the authenticated transcript. The interactive relay
// owns Wake submission, and the Python reporter owns token aggregation and PostMQ writes.
if (args is not [var repository, var task, var login, var output, var server] ||
    repository.Split('/') is not [var owner, var repo] || !Guid.TryParseExact(task, "D", out _) ||
    !Path.IsPathFullyQualified(output) || server.Length is < 1 or > 64 ||
    server.Any(character => !char.IsAsciiLetterOrDigit(character) && character is not ('-' or '_')))
{
    return 2;
}

using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(48));
try
{
    var token = await Console.In.ReadLineAsync(deadline.Token);
    if (string.IsNullOrWhiteSpace(token))
    {
        return 2;
    }

    var workspace = Path.GetDirectoryName(output)!;
    await using var client = new CopilotClient(new CopilotClientOptions
    {
        Mode = CopilotClientMode.Empty,
        Runtime = RuntimeConnection.ForSpawnedStdio(baseDirectory: workspace, workingDirectory: workspace),
        GitHub = new ClientGitHubOptions { Token = token, UseLoggedInUser = false },
    });
    await client.StartAsync(deadline.Token);
    var account = await client.GetAuthStatusAsync(deadline.Token);
    if (!account.IsAuthenticated || !string.Equals(account.Login, login, StringComparison.OrdinalIgnoreCase))
    {
        return 3;
    }

    var connection = await client.Rpc.Sessions.ConnectAsync(task, deadline.Token);
    if (!string.Equals(connection.Metadata.Repository.Owner, owner, StringComparison.OrdinalIgnoreCase) ||
        !string.Equals(connection.Metadata.Repository.Name, repo, StringComparison.OrdinalIgnoreCase) ||
        !Guid.TryParse(connection.SessionId, out var runtime) ||
        !Guid.TryParse(connection.Metadata.SessionId, out var metadataRuntime) || metadataRuntime != runtime)
    {
        return 4;
    }

    await using var session = await client.ResumeSessionAsync(connection.SessionId, new ResumeSessionOptions
    {
        WorkingDirectory = workspace,
        EnableConfigDiscovery = false,
        // Empty mode requires an explicit tool list. Keep the repository inbox tools available
        // to the attached agent without registering a server or approving any calls here.
        Tools = new() { AvailableTools = [$"mcp:{server}-get_pending", $"mcp:{server}-ack"] },
        Events = new() { IncludeSubAgentStreamingEvents = false },
        AllowTranscriptRecovery = false,
        SuppressResumeEvent = true,
        ContinuePendingWork = false,
    }, deadline.Token);
    if (!Guid.TryParse(session.SessionId, out var resumedRuntime) || resumedRuntime != runtime)
    {
        return 4;
    }

    var events = await session.GetRawEventsAsync(deadline.Token);
    if (!events.Any(item => EventType(item) == "session.start"))
    {
        return 5;
    }

    var normalizedRuntime = runtime.ToString("D");
    using var writer = new StreamWriter(new FileStream(output, FileMode.CreateNew, FileAccess.Write));
    writer.WriteLine(JsonSerializer.Serialize(new
    {
        type = "session.start",
        data = new { sessionId = normalizedRuntime, hadUserMessages = events.Any(item => EventType(item) == "user.message") },
    }));
    foreach (var item in events.Where(item => EventType(item) is "assistant.usage" or "session.usage_record"))
    {
        var data = item.GetProperty("data");
        if (EventType(item) == "session.usage_record" && data.TryGetProperty("usage", out var wrapped))
        {
            data = wrapped;
        }

        var accounting = data.GetProperty("accounting");
        if (!Guid.TryParse(accounting.GetProperty("sourceSessionId").GetString(), out var source))
        {
            return 5;
        }
        if (source != runtime)
        {
            // Forks can include parent usage. The reporter only bills the authenticated runtime.
            continue;
        }

        writer.WriteLine(JsonSerializer.Serialize(new
        {
            type = "session.usage_record",
            timestamp = item.GetProperty("timestamp").GetString(),
            data = new
            {
                usage = new
                {
                    model = data.GetProperty("model").GetString(),
                    accounting = new
                    {
                        sourceSessionId = normalizedRuntime,
                        sequence = accounting.GetProperty("sequence").GetInt32(),
                        usageId = accounting.GetProperty("usageId").GetString(),
                    },
                    copilotUsage = new
                    {
                        tokenDetails = data.GetProperty("copilotUsage").GetProperty("tokenDetails").EnumerateArray()
                            .Select(detail => new
                            {
                                tokenType = detail.GetProperty("tokenType").GetString(),
                                tokenCount = detail.GetProperty("tokenCount").GetInt64(),
                            }).ToArray(),
                    },
                    cacheTtlSeconds = data.TryGetProperty("cacheTtlSeconds", out var ttl) ? ttl : default(JsonElement?),
                },
            },
        }));
    }
    return 0;
}
catch (Exception)
{
    // SDK exception text can carry transcript details. The relay reports a bounded retry.
    return 1;
}

static string? EventType(JsonElement item) => item.GetProperty("type").GetString();
