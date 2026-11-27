# Validation — v1.4.0-rc.5

2026-11-27. Python 3.13, AstrBot 4.27.5 dependencies.
Local public suite: 334 tests in 87.277 seconds, 330 passed and 4 explicitly skipped vendor-internal tests.
Two additional public compatibility/export checks passed independently after the suite.
The tagged CI runs the final 336-test suite again before publishing any assets.
The final private integrated candidate passed 266 tests in 81.744 seconds; this is separate evidence and is not the public package pass count.

Tests use temporary files/databases, synthetic identities and simulated model/SSH/scheduler services.
Windows runner tests exercise durable request deduplication, permissions, cancellation and protocol with Linux-hosted fakes;
they do not prove actual Windows Task Scheduler or CLI authentication.
Optional vendor-internal integration tests are explicitly skipped because their sources are not shipped.
Real QQ reception, model calls, Windows end-to-end work, fresh installation and production rollback remain target-environment acceptance items.
This package does not upgrade the maintainer deployment automatically and is published as a prerelease.
