# JIT, external storage, and console spacing corrections

Recovery checkpoint: annotated tag
`checkpoint/20261129-jit-storage-console` at `76e3603146c3b267d182ee62632016db80c24982`,
pushed to `origin` before editing. Existing untracked `output/` files were left
separate from the checkpoint and commits. No release was created for the tag.

Follow-up checkpoint: annotated tag
`checkpoint/20261129-storage-add-verify-progress` at
`ef93e572cb7fd42dcb58d88085450bd69c090b16`, pushed before the follow-up edits.
Verification display checkpoint: annotated tag
`checkpoint/20261129-verification-state-lifetime` at
`0ca61bcabc1d32671941317b2e4554da57dfa923`, also pushed before editing.

## JIT failure attribution

A device connection timeout occurred during a mounted-DDI check. The classifier
recognized "timed out" but missed the library's "Operation Timeout" spelling,
then treated the preparation stage as proof of a DDI defect. The preceding
loopback probe also reported routing over Wi-Fi instead of a VPN. This evidence
supports a failed local debug connection; it does not establish corrupt DDI files.

The shared classifier recognizes the transport error during all device stages.
A DDI check stage alone no longer proves a DDI defect, and missing developer
services receive service guidance. Internet failures during an actual DDI
download retain download guidance. Setup, Play preparation, debugger attachment,
and explicit DDI redownload all use the same classifier.

## External storage controls

Mapping changes were guarded by automatic recovery audits of unfinished downloads,
while the settings page showed only a generic instruction to stop games and
downloads. It also failed to observe all owners of that guard directly. The
settings page now observes runtime and Steam state, publishes folder-check state,
and explains the specific owner. Adding folders is always enabled. Additions
retain picker authorization and queue behind ongoing disk probes; new mappings
can be appended while existing mappings are in use. Reauthorizing an unchanged
target also preserves its active security scope. Replacing an existing mapping's
target still requires exclusive runtime ownership. Automatic recovery can be
paused; removal and disconnect locks remain held until cancelled workers finish.
Paused audits do not automatically restart in the same app session. Explicitly
resuming a download still verifies and repairs its pinned location.

The default for future downloads can be chosen while current operations run;
existing updates and unfinished downloads retain their locations. The existing
limit is 16 non-overlapping mappings, shared across all external folders and
applications. There was no one-mapping limit.

Verification reports its actual checked bytes, total bytes, checked blocks, and
total blocks. The recovery audit and the shared download preparation scan both
publish progress, throttled to five updates per second plus start/completion.
The game details, artwork overlay, and active background download progress use
these values. Internal and external resumed installs share the preparation path.
Late updates from a cancelled or replaced operation are rejected.
Paused, queued, and failed downloads hide stale preparation progress; an active
automatic recovery audit still shows progress while its download is paused.

## Console cell width

Wine's console host replaced average character width with maximum glyph width
for double-byte output code pages. CJK fonts can have a maximum width twice the
ASCII width, so ASCII characters were drawn in overly wide cells. The shared
console host now uses narrow cell metrics for both the window and font settings
preview. The overlay is applied to ARM64EC, AArch64, and i386 PE build routes.
It does not change text, encoding, or the output code page and contains no
application-name conditions.

## Validation and boundaries

- Local release/policy suite: 125 tests, 11 platform-dependent skips, no failures.
- Production console font-selection functions reproduce the old spacing and
  verify corrected widths for code pages 437, 936, 932, 949, 950, and 65001 at
  multiple font sizes, without changing selected font or line height.
- JIT routing and storage source checks passed locally. macOS CI runs the
  production Swift classifier, storage controls, and cancellation regressions;
  this Windows host has no Swift compiler.
- The first macOS run passed the JIT and external storage regressions, then
  failed compiling the recovery test because two local variables were named
  `audit`. The follow-up renames the task variable and tests real audit progress
  through intact, damaged, and missing blocks.
- The regressions cover shared behavior using controlled fonts, filesystem
  fixtures, and worker lifetimes. This host cannot retest the iPad's VPN, USB
  authorization, live SwiftUI interaction, or visual console rendering. Mixed
  CJK console rendering and individual games still require device validation.

The final delivery report records the actual CI result and IPA artifact.
