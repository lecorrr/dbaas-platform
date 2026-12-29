# For customers: what you get, and how your program survives a failover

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

Nobody deletes a database by a slip of the finger: `dbaas unprotect orders` comes before `dbaas delete orders`. After
that everything is gone, and there is no way back.

## Where it is

| Address | Leads to |
| --- | --- |
| `orders-rw` | The primary, whichever server that is now |
| `orders-ro` | The others. They may be a moment behind |

Only programs in your own namespace get there. One that has just started is let through after up to two seconds, and
refused until then.

In PostgreSQL you are the owner of the database `app` and no superuser. It takes 47 connections. If many copies of your
program run, give each a small pool, and leave a few connections free: the platform needs one to ask how the database
is.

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
