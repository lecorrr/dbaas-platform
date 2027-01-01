# dbaas-platform

[![CI](https://github.com/lecorrr/dbaas-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/lecorrr/dbaas-platform/actions/workflows/ci.yml)

Databases as a service for a regional cloud. A customer orders PostgreSQL or Redis with one command, gets an address and
a password, and never hears of the servers behind it. When one of those dies, another one takes over, and no write that
was confirmed is lost. When all of them are gone, everything comes back from a second site, and what lies there has been
restored and compared before anybody needs it. It runs on one computer, and one command removes it again.

[Українською](README.uk.md)

The cloud and its customers, a web shop and a clinic, are made up. This is a lab and not a story about production. Every
time in it was measured on it, and what could not be tried says so.

## What happens when it breaks

Six programs of a customer write while something is broken on purpose. Afterwards every write that was confirmed to them
is looked up on each of the three servers. Confirmed means that two servers have it: that is a `COMMIT` in PostgreSQL,
and `WAIT 1` in Redis. `make drill NAME=server-dies` does it again on your computer.

<!-- faults -->
| Drill | What happens | Nobody could write: PostgreSQL | Redis | Confirmed writes lost |
| --- | --- | --- | --- | --- |
| `planned-move` | Both primaries move to another server while people work | 17.3 s | 4.5 s | 0 of 10,742 |
| `primary-dies` | The main process of both primaries is killed | 23.4 s | 8.5 s | 0 of 9,715 |
| `much-at-once` | A customer loads 600 MB into PostgreSQL within seconds, and then both primaries are killed | 23.3 s | 8.4 s | 0 of 34,484 |
| `primary-hangs` | Both primaries hang: their processes are there and answer nobody | 32.4 s | 10.3 s | 0 of 10,223 |
| `disk-lost` | Both primaries lose their disk with everything on it | 24.7 s | 8.9 s | 0 of 15,888 |
| `second-site-hangs` | The second site hangs, and at the same moment both primaries move to another server | 45.6 s | 2.9 s | 0 of 20,755 |
| `server-dies` | The server with both primaries loses its power | 47.6 s | 12.5 s | 0 of 12,658 |
| `server-hangs` | The server with both primaries stands still, and later goes on as if nothing had happened | 68.7 s | 12.4 s | 0 of 20,448 |
| `server-cut-off` | The server with both primaries loses the network to the others | 53.7 s | 12.4 s | 0 of 24,089 |
| `two-down` | Two servers, one of them with both primaries, lose their power for a minute. The last one waits | 91.8 s | 99.4 s | 0 of 6,444 |
| `blackout` | All three servers lose their power at the same moment, and get it back five seconds later | 42.5 s | 41.7 s | 0 of 5,344 |

The longest of 3 runs each, measured on 2027-01-01 with 24 threads and 30 GiB of memory.
<!-- end -->

[Who decides, where the seconds go, and which settings are not the default](docs/failover.md). Some of these zeros were
not zeros at first: [what the drills found](docs/what-the-drills-found.md) begins with 1,186 lost writes.

## What comes back when it is gone

A replica repeats a mistake within a second. So whatever customers write also goes to a second site, where nobody can
delete it for eight days, not even the platform. These two drills destroy what no other server has, and count
afterwards what a backup has brought back.

<!-- losses -->
| Drill | What happens | Back after: PostgreSQL | Redis | Missing: PostgreSQL | Redis |
| --- | --- | --- | --- | --- | --- |
| `data-deleted` | Somebody deletes a table and thousands of keys by mistake, and both databases are ordered as they were a second before | 114 s | 23 s | nothing | nothing |
| `all-servers-lost` | All three servers are lost with their disks, and three new ones get what the second site has | 206 s | 206 s | the last 57 s | the last 5 s |

The longest of 3 runs each, measured on 2027-01-01 with 24 threads and 30 GiB of memory.
<!-- end -->

[What goes there and when, whether it is any good, who could destroy it, and what to do on a bad day](docs/backups.md).

## What is in it

**Ordering.** Kubernetes itself learns what a database is, and refuses an order that makes no sense. An operator, in two
copies on two servers, turns it into servers, disks, addresses and passwords. What holds a database together can only be
deleted with it, and whatever else somebody deletes by mistake is back within half a minute.

**PostgreSQL 17 and 18.** [CloudNativePG](https://cloudnative-pg.io/) runs it, and a commit waits until a second server
has it. If nobody can tell which server has everything, none becomes the primary.

**Redis 8.** The operator runs it itself, with a Sentinel beside each server. A server that starts asks the majority
first who the primary is, and an empty disk never wins over a full one. A primary that is cut off is stopped before the
others choose a new one.

**Backups.** Customers see what can be restored, and bring back any second of the last seven days as a new database,
without asking anybody. The platform restores the newest backup of every database, once by itself and once from the one
before it with the log, and says so when the two are not the same. If the second site is slow or gone, the databases
work on.

**Everything again.** `make rebuild` makes new servers after all of them were lost, and every database comes back under
its old address and with its old password.

**Customers kept apart.** Each has its own network and its own key to the second site, reads no password but its own,
may order five databases, and can change nothing else in Kubernetes. Tests try to get from one customer to the other,
and to do what only the platform may.

**Thirteen drills**, from a planned move to the loss of all servers. They break something on the server where it hurts
most, and fail when a single confirmed write is missing, or after a loss more of them than PostgreSQL's last 70 seconds
and Redis' last 15 had.

What it must never do, what happens when each part fails, and what the decisions cost:
[ARCHITECTURE.md](ARCHITECTURE.md).

## Run it

You need Linux on x86-64, Docker Engine 28 or newer, its Compose plugin 2.24 or newer, make and
[uv](https://docs.astral.sh/uv/). The three servers and the second site can take 11 GiB of memory and no more; with two
databases they take about 3. On the disk the lab takes 11 GB at first, and it asks for 16, or for 7 when only a new
version comes. Both are checked before anything starts.

```bash
make up
```

The first time this downloads 970 MB. Without the download it took 100 seconds on a machine with 4 threads. If something
interrupts it, the same command goes on where it was. Then you are the shop, and order something:

```bash
export KUBECONFIG=.lab/shop.kubeconfig
```

```bash
uv run dbaas create carts --engine redis
```

```text
carts: Creating, 0 of 3 servers ready
carts: Creating, 2 of 3 servers ready
carts: Ready, 3 of 3 servers ready
carts is ready after 13 s. Its address and password: dbaas uri carts
```

A PostgreSQL takes a minute:

```bash
uv run dbaas create orders --engine postgresql
```

```bash
uv run dbaas list
```

```text
NAME    ENGINE         PLAN   PHASE  PRIMARY   MESSAGE
carts   redis 8        small  Ready  carts-0   3 of 3 servers ready
orders  postgresql 18  small  Ready  orders-1  3 of 3 servers ready
```

[What a customer gets, and what a program needs to survive a failover](docs/for-customers.md). Now break it:

```bash
make drill NAME=server-dies
```

`make drill` alone lists them all. Two minutes after a database was ordered, this shows what of it can come back, and
`dbaas restore` brings it back:

```bash
uv run dbaas backups
```

```text
ARCHIVE          DATABASE  ENGINE         FROM                  UNTIL                 CHECKED               MESSAGE
carts-fa06c15b   carts     redis 8        2026-12-30T05:44:29Z  2026-12-30T05:59:02Z  2026-12-30T05:55:03Z
carts-fa06c15b   carts     redis 8        2026-12-30T05:44:14Z  2026-12-30T05:44:16Z
carts-fa06c15b   carts     redis 8        2026-12-30T05:42:50Z  2026-12-30T05:43:52Z
orders-a2eab4a4  orders    postgresql 18  2026-12-30T05:46:03Z  2026-12-30T05:59:13Z  2026-12-30T05:59:09Z
```

Each line is a time without a hole, and a new primary begins another one. `CHECKED` says when the platform has restored
the newest backup and compared it, which takes a quarter of an hour the first time.

## It takes memory, and gives it back

| Command | What it does |
| --- | --- |
| `make stop` | Stops everything. The databases stay |
| `make up` | Goes on from there. After a minute all databases work again |
| `make purge` | Deletes the servers, their disks, the backups, our images and the keys. The images from the internet stay |

## Checks

```bash
make check
```

That is formatting, linting, types, the unit tests, and faults that are put into the core on purpose to see whether a
test notices. It needs no lab and no Docker. `make test-lab` asks the running lab: the customer's command line from
order to deletion, what Kubernetes refuses, and whether one customer gets to the other. The pipeline does all of this,
builds the lab from nothing, and runs every drill.

## Layout

| Folder | What it holds |
| --- | --- |
| `src/dbaas` | The product: the operator, the backups, and the customer's command line. `core` decides and touches nothing outside |
| `src/dbaas/pod` | The scripts that run in a Redis pod: start, sentinel, readiness |
| `src/dbaas_archiver` | What runs beside every Redis and sends its data to the second site |
| `src/dbaas_lab` | The provider's side on this computer: the servers, the second site, the drills, the measurements |
| `deploy` | What a database is, the operator, and the changes to CloudNativePG and its plugin for backups |
| `lab` | How a container becomes a server or the second site, and every image by its digest |
| `tests` | `unit` needs nothing, `lab` needs the lab |

## What it is not

- **Not three computers.** All servers share one kernel and one power supply. `docker kill` takes a server's processes
  away, but not what the computer still has in memory for its disk. A real power cut can lose more, and that was not
  tried.
- **Not two sites.** The second one is a container beside the others, on the same disk. In a real cloud it is another
  building, and other people have its keys.
- **Not reachable from outside.** Only programs in the customer's own part of Kubernetes get to a database, and Redis
  does not encrypt its connections.
- **Not changeable.** An order cannot be changed yet, only deleted: no other plan, no newer version.
- **Not watched.** Nobody is called at night. Service levels, alerts and what to do about them come with 0.3.

## If it does not start

| What you see | What it is |
| --- | --- |
| `Pool overlaps with other one on this address space` | Another network uses 10.79.0.0/24. Before the first `make up`, this gives the lab another one: `sed -i 's/10\.79\.0\./10.89.0./g' compose.yaml src/dbaas_lab/*.py deploy/platform/*.yaml` |
| `the lab needs Docker Engine on Linux` | Docker Desktop and rootless Docker hide the servers' addresses from this computer |
| `too many open files` in `docker logs dbaas-server1` | The servers use 62 of the 128 watchers that root may have, and something else has the rest: `sudo sysctl fs.inotify.max_user_instances=512` |
| `dbaas` cannot import something | A sourced ROS 2 puts its own packages first. `env -u PYTHONPATH uv run dbaas list` |

## License

MIT, see [LICENSE](LICENSE). Redis 8 is not under it: the lab uses the official image, and
[ARCHITECTURE.md](ARCHITECTURE.md) says what its license means for a cloud.
