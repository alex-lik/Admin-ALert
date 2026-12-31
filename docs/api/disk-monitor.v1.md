# Disk monitor 4.11 — standalone local check
Visor task_D4Vbwelj56. Reusable, independent of desktop UI choice (3.26 remains separate).
Based on the canonical source adapter PR9 bacc8919, owner dev 56c6dff.
No server route, database, provider, permission or notification policy changes.

## Preview first

From server/ with Python 3.11+ and existing dependencies, run the module with explicit
local path and nonsecret stable project/host/source-instance/volume identifiers:
```sh
python -m app.services.disk_monitor --project fixture-project --host fixture-host \
  --source-instance fixture-disk --volume data --path /mnt/fixture-data \
  --low-percent 10 --recovery-percent 15 --severity warning
```
Use a real local mount root on Linux/macOS or drive root on Windows; for an intentional
directory on an already verified local filesystem use --allow-directory. Do not monitor
UNC/network shares or a stale/missing mount as its parent filesystem. No automatic
mount discovery, paths, credentials or machine inventory in output. A failed probe is
unknown/error, never a recovery. Integer threshold decisions: <= low fires, >= recovery
clears an already active local incident, middle range holds prior phase. Zero free is
valid. One fixed severity per monitor: duplicate server firing does not upgrade an
existing profile (quiet-hours semantics differ); changing severity/threshold/path/
destination requires reconciliation of prior state, not a new unreviewed incident.
Preview is stateless (no previous phase available), never writes state or sends HTTP;
it emits a canonical candidate firing only when currently low, not a fake resolved.

## Optional delivery (disabled by default)
Do **not** enable until project-scoped dedup and resolved replay suppression PR2/8,
actual server project key binding, reviewed TLS and staging acceptance. The operator
sets ADMIN_ALERT_EVENTS_URL to exact HTTPS /api/v1/events and ADMIN_ALERT_API_KEY
from an authorized project secret store. No URL query/userinfo, no CLI secret, no TLS
bypass, no redirect, no proxy inheritance or automatic retry. Add --send and --state
with an absolute file under an existing owner-private local directory (POSIX mode
0700, Windows ACL restricted to scheduling user). Never share it across hosts/NFS.
The same source instance/volume/state must be reused; do not migrate an existing key
without reconciling incidents. One scheduler/process per monitor.

The reusable pure cycle (also for future desktop integration) uses canonical cron
adapter identity (project, source instance, host, unique check per volume/host), with
measurement summary, UTC timestamp and fixed nonsecret volume alias; no raw path.
First healthy is local bootstrap, no misleading resolved. One firing/recovery
transition per stable state; repeated active does not imply ongoing server incident
or auto-reopen an expired/manually closed alert. Operator must reconcile server state
if needed. A matching bounded JSON 202 EventAccepted is ingest acceptance only, not
delivery, human ACK or guarantee of another escalation. An unknown/failed response
or crash after local pending mark stops further submissions, even on restart: never
automatically replay an uncertain result or interpret HTTP errors as healthy.

In send mode the file is bounded/strict, config+destination scoped and atomically
replaced after file fsync (directory fsync on POSIX). O_EXCL local lock prevents
parallel scheduler runs. Pending state is durable *before* network request, and
stable state after exact matching receipt. If a process crashed, inspect running
processes and state; only the operator may remove a stale lock once the process is
confirmed stopped. Verify the exact project/incident key and authoritative server
event; use the same arguments and --reconcile-confirmed active|healthy instead of
--send only after independent authorization/evidence. That local action sends
nothing, never claims delivery. No automatic retries, state recreation on corruption,
or shared/remote lock guarantee. Exit 0 = local preview/known transition/no event or
explicit reconciliation; exit 2 = coarse error/uncertain, never print server body/key.
Native Windows ACL, actual filesystem durability, TLS/stage integration and safe
cron/desktop lifecycle remain release gates. No live calls or deployment.

## Isolated tests
```sh
cd server
python -m unittest discover -s tests -p test_disk_monitor.py -v
```
All tests use synthetic samples and mocked HTTP. StateFilesystemTests requires a
private writable temp directory; run on isolated Linux and Windows. Run full make check
before merge, and test actual scheduler/permission/real HTTPS against authorized staging,
not production. Existing source adapters, API contract and desktop agent remain independent.

### Development acceptance (31 Dec 2026)
Actual 27/27 Python 3.12/Pydantic runtime tests passed: 13 new monitor tests and 14 exact source-adapter regressions, plus six AST parses. Exact modules ran from memory (read-only workspace); prior schema bytes supplied from the exact hosted fixture. The canonical adapter regressions and new disk tests check zero/hysteresis, scoped dedup, invalid mount/status, no raw path, durable pending sequencing, exact typed 202, TLS/no proxy/no redirect, no retry and CLI preview. The physical atomic-file/lock pair is explicitly not run here because no writable temporary directory exists. No actual provider call or live disk monitor installation.
