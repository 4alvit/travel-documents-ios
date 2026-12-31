# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The history before 0.1.2 is in [RELEASE_NOTES.md](RELEASE_NOTES.md) and in each
GitHub release.

## [0.1.3] - Unreleased

### Changed

- fix(recovery): allow the hosted recovery job on the schedule event (#147)
- ci: render the toolkit pin at 6b70855d (#145)
- ci: render the toolkit pin at 4b3bddac (#144)
- ci: render the toolkit pin at 1848c1ca (#143)

### Upgrade

TODO(release-owner)

### Security

TODO(release-owner)

## [0.1.2] - 2026-12-22

### Changed

- Published through the estate's versioned release pipeline instead of a hand-cut
  channel: nightly, beta, RC and stable share one build adapter, one candidate
  manifest and one promotion rule, and the artifacts are named for the version
  and channel they were built for.
- The purchase sheet now receives a StoreKit session that never had its dialogs
  disabled, and names the state the app reached when the sheet did not appear, so
  a purchase that fails to open reports what it saw instead of a blank sheet.

### Upgrade

Install the simulator preview over the previous one, or keep the old app until the
new packet registers correctly: the data format did not change and backups taken by
0.1.1 restore into 0.1.2. The app reports its version placeholders in a plain
development build; only a release build carries the stamped numeric base and build
number. Nothing here changes on-device behaviour beyond the purchase sheet above.

### Security

No assigned vulnerability identifier is addressed by this release. The artifacts
stay an unsigned Simulator preview: they are not signed device builds, grant no
TestFlight access, and cannot charge a real StoreKit payment. Exported packets
remain unencrypted, so keep choosing a trusted destination.
