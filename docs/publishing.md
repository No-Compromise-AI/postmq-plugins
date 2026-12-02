# Publishing ownership

## Generated and maintained files

The existing Claude marketplace/plugins come from the canonical PostMQ kit. This public repository is
their distribution and review surface. Maintained guidance and proposed specifications are authored here;
contributors need no private kit access to edit or check them.

`.postmq-generated.json` records `schema_version: 1`, generator `postmq/claude-plugin`, three
`plugin_versions`, and a `files` map with each file's SHA-256 and executable flag. It excludes itself.
Permitted destinations are `.claude-plugin/marketplace.json`, optional `.claude-plugin/README.md`, and
the complete trees under `plugins/postmq-session`, `plugins/postmq-wake` and `plugins/postmq-claim`.
Paths are normalized relative regular files, without symlink traversal. Public checks reject unowned
files in those namespaces, missing files, byte/mode drift and ownership of maintained files.

The manifest records the current owned file inventory and versions: the marketplace, the generated
`.claude-plugin/README.md`, and the three plugin trees. The publisher must never overwrite root `README.md`, license,
policy, specs, schemas, SDK/resource guidance, examples, conformance, checks or `.github`. Removing obsolete generated files
requires evidence of prior ownership and unchanged content; never sweep directories or discard edits.

Windows VS Code Copilot uses a separate inventory at `.postmq-copilot-generated.json`. It owns only
`.github/plugin/marketplace.json` and the complete `plugins/postmq-copilot/` tree. It lists the version
and SHA-256 and executable flag of every generated file. The Claude publisher's inventory and paths
stay as they are. Copilot publication validates the metadata against the catalog and rejects changed
or extra bytes. Version checks compare committed files and modes to the first parent. An update to
an existing package uses a higher version. Review the generated inventory against the independently
reviewed canonical kit and actual VS Code qualification before each public release.

## Release procedure

1. Fix generated behavior in the canonical kit and verify the integration there. Export only explicitly
   public artifacts, never private planning records, credentials or transcripts.
2. Generate into an isolated checkout and compare ownership before applying changes. Refuse unexpected
   files, changed generated content, symlinks, path escapes and version regressions. Changing an installed
   plugin requires a higher plugin version; preserve marketplace/install identities.
3. Run the [public gate](../README.md#contribute-and-verify), inspect the full diff and obtain independent
   review of the final change. Publishing credentials stay outside public CI.
4. Open a PR. Publishers cannot bypass integrity checks or write directly to protected main. Verify
   final-head CI, obtain required review, merge with authority and verify the resulting tree.
5. Release tags identify that verified main commit and are immutable. Verify downloadable manifests and
   installation paths before announcing availability. Publication does not authorize installing into
   user sessions or enabling wake/resource access for them.

Future SDK packages and PmP schemas require their own reviewed publishing design and evidence.
This procedure creates no registries, deployed services or implementation of proposed PmP/A2A behavior.

### Maintained adapter source distribution

Version 0.2.1 is an experimental source distribution under `resources`, not generated plugin content or
a registry package. Its version is declared in `tools/build_resource_adapter.py`; it is independent of
plugin versions and receipt-provider identifiers such as `linux-procscan-v2`. See the
[source-bundle quickstart](../README.md#build-an-adapter-source-bundle) and
[host integration guide](../resources/host/README.md). Maintainers review the
explicit source inventory, license provenance, synthetic fixtures, complete public gate and final PR CI.
Keep operational profiles, private host details, transcripts, credentials and qualification records out of
the public tree. Source imports need an allowlist and must not copy private directories wholesale.

After the required public maintainer review and merge, source bundles may be assembled with the documented
tool and verified against an independently retained manifest SHA256. Generated plugin version/ownership
remains unchanged. No installation, live resource registration, device support certification or paid
service activation is implied. A future downloadable release must publish its exact commit, version,
manifests and qualified combinations through a separately reviewed release; no such release is created here.

## Dependency and license maintenance

Dependabot proposes GitHub Actions updates. Verify each full hash against its official repository/release,
review and test it. Initial checkout is [v7.0.1](https://github.com/actions/checkout/releases/tag/v7.0.1),
commit `3d3c42e5aac5ba805825da76410c181273ba90b1`. The public gate uses hosted Python without third-party
Python packages. Versioned settings do not prove live settings; use the [readback procedure](repository-security.md#verification-and-changes).

The workflow and Dependabot files use JSON syntax, which is valid YAML, so their exact policy can be
checked with Python's standard library. CI fetches two commits and checks the proposed commit's patch
against its first parent, including GitHub's synthetic PR merge commits. Locally, `git diff --check`
also checks your uncommitted patch. The test runner rejects empty discovery, skipped tests and failures.

Required CI also compares each complete plugin tree's committed Git blob IDs and executable modes
against `HEAD^1`, and reads both versions from the corresponding `plugin.json` Git objects. Any plugin
file addition, removal, rename, byte change or executable-mode change requires a strictly higher numeric
`major.minor.patch` version without leading zeroes, suffixes or metadata. Updating manifest hashes alone
does not satisfy this check. The legacy parent need not contain an ownership manifest, but its plugin
trees and versions must be readable. Missing parent history fails closed; checkout depth two supplies it.
Changes only to the root ownership manifest, generated `.claude-plugin/README.md` or
`.claude-plugin/marketplace.json` do not themselves require a plugin-version bump. Marketplace identity
and plugin source paths remain independently guarded by the ownership/installation checks; this
metadata exemption does not authorize renaming them or redirecting installations.

Run the README checks with `PYTHONDONTWRITEBYTECODE=1` (or Python's `-B` switch) before publisher use.
This prevents new `__pycache__` artifacts; it does not remove existing files. If the publisher reports
ignored files, inspect them and remove only artifacts you own, or use a fresh clean review worktree.
The version gate reads committed changes; commit the proposed plugin output before running the final
release check. Review uncommitted changes separately. A local check on a branch's final commit is not
a substitute for the required PR merge check against the target branch.

[LICENSE](../LICENSE) is the unmodified [official Apache 2.0 text](https://www.apache.org/licenses/LICENSE-2.0.txt).
No third-party implementation is imported by this foundation. Later imports require provenance,
compatibility and notice review. Do not invent attribution or imply licensing grants access to external
services, trademarks or proprietary client runtimes.
