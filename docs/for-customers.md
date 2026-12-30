# For customers: what you get, how your program survives a failover, and how to get back what is lost

## What you can order

| Plan | Processor | Memory | Disk |
| --- | --- | --- | --- |
| `small` | 0.5 | 256 MiB | 1 GiB |
| `medium` | 1 | 512 MiB | 4 GiB |

That is what each server has. A database has three of them on three machines, or one with `--single`, which nothing
replaces when it is lost. There are PostgreSQL 17 and 18, and Redis 8. The platform needs a few names for itself, such
as `customer` and all that end with `-app`, and says so if you order one.

```bash
export KUBECONFIG=.lab/shop.kubeconfig
uv run dbaas create orders --engine postgresql
uv run dbaas uri orders
```

The last one prints the address with the password in it. A program in Kubernetes takes it from the Secret `orders-app`,
where it is called `uri`, and never from its own pod: Secrets are encrypted there, pods are not, and a copy of both goes
to the second site every five minutes.

Nobody deletes a database by a slip of the finger: `dbaas unprotect orders` comes before `dbaas delete orders`. After
that it is gone, and for a week it can [come back](#how-to-get-back-what-is-lost).

## Where it is

| Address | Leads to |
| --- | --- |
| `orders-rw` | The primary, whichever server that is now |
| `orders-ro` | The others. They may be a moment behind |

Only programs in your own namespace get there. One that has just started is let through after up to two seconds, and
refused until then.

In PostgreSQL you are the owner of the database `app` and no superuser. It takes 45 connections. If many copies of your
program run, give each a small pool, and leave a few connections free: the platform needs one to ask how the database
is. Up to half of the disk is for PostgreSQL's log, so plan with the other half.

In Redis you may do everything except run the server: no `CONFIG`, no `SHUTDOWN`, no `MIGRATE`. Channels whose name
begins with an underscore are the platform's: you can listen to them, and not write. If Redis is full, it refuses writes
and throws nothing away.

## When a write is safe

Safe means that it survives the loss of any one server.

**PostgreSQL:** when `COMMIT` has been answered, two servers have it on their disks.

**Redis:** `OK` only means that one server has it. Ask with `WAIT 1 1000` after it, on the same connection. The answer
is how many others have it, and from 1 on it is safe. That takes less than a millisecond. If it also has to survive that
all machines lose their power at the same moment, ask with `WAITAOF 1 1 3000`. It waits until the write is on two disks,
which takes about a second.

An error or no answer means that nobody knows. The write may be there or not. Give every write a key of your own, so
that you can send it again: `INSERT … ON CONFLICT DO NOTHING`, or a plain `SET`.

Two traps:

- **`WAIT` on another connection of a pool** says yes at once, because that connection has written nothing.
- **A commit that you cancel while it waits** is answered with `COMMIT` and a warning, `canceling wait for synchronous
  replication due to user request`. Then only one server has it. Treat that warning as an error.

## What your program needs

A server that is gone does not say so. Without these settings a program can wait for minutes for an answer that will not
come.

| Where | Setting |
| --- | --- |
| PostgreSQL | `connect_timeout=2 tcp_user_timeout=2000 keepalives_idle=1 keepalives_interval=1 keepalives_count=2` |
| PostgreSQL, for every answer | A limit of 2 seconds in your program or its driver, for example `socketTimeout=2` in Java |
| Redis | 2 seconds for connecting and for every answer |
| DNS, in the pod's `dnsConfig` | `timeout:1 attempts:3` |

The limit for every answer is not one of PostgreSQL's own settings, and is easily forgotten. A server that hangs can
keep its connections alive, and then the first line notices nothing. Without the second one a program waited for as long
as the server hung, while others had been writing to the new primary for a while. What takes longer than you need gets a
longer limit.

After any error, close the connection and open a new one. `orders-rw` leads to the new primary by then, or soon.
[How long that takes](../README.md#what-happens-when-it-breaks) was measured.

| What Redis says | What it means |
| --- | --- |
| `READONLY` | This is no longer the primary. Connect again |
| `NOREPLICAS` | The primary is alone and takes no writes, because they could be lost with it |
| `OOM` | The database is full |
| `NOPERM` | This command or this channel is the platform's |

A program that does all this is [`customer.py`](../src/dbaas_lab/customer.py). It is the one that writes in the drills.

## How to get back what is lost

Everything you write also goes to a second site, and every second of the last seven days can come back from there. You
need nobody for it:

```bash
uv run dbaas backups
```

```text
ARCHIVE          DATABASE  ENGINE         FROM                  UNTIL                 CHECKED               MESSAGE
carts-5e6f7a8b   carts     redis 8        2026-12-24T09:12:31Z  2026-12-31T14:07:12Z  2026-12-31T09:22:40Z
orders-0a1b2c3d  orders    postgresql 18  2026-12-24T09:10:02Z  2026-12-31T14:06:55Z  2026-12-31T09:20:18Z
```

Any second from `FROM` to `UNTIL` can be restored. If a database has two lines, the time between them cannot be chosen.
Mostly these are one or two minutes in which it got a new primary. Nothing that you wrote in them is missing later.
`CHECKED` says when the platform has last restored the newest backup and compared it with the one before.

Somebody has deleted a table at 14:03. Order the database as it was before, under a new name:

```bash
uv run dbaas restore orders --as orders-before --to 2026-12-31T14:02:59Z
```

That is a new database, beside the old one and with a password of its own. A small one is there after one or two
minutes. Then look what you need from it: point your program to it, or copy back what is missing. Your old database is
never touched.

Without `--to` you get everything that has arrived, and of a database that is deleted, take the name in the first
column. Wait until it says `Ready`. Before that the platform looks whether it really is everything, and if something is
missing, because the second site is away just then, it throws the new database away and begins anew, with whatever you
have written there. `dbaas list` says so. If you cannot wait for the end, order a moment before it.

- **The end of what you wrote takes a moment to get there:** up to 70 seconds with PostgreSQL, and up to 15 with Redis.
  If you ask for a second that is still on its way, the order waits for it.
- **The time means the end of that second**, and needs its zone, `Z` or `+02:00`.
- **Redis keys whose time to live is over by now** are gone at once, although they were there at that moment.
- **What two servers had not confirmed** may be in it or not, as after a failover.
