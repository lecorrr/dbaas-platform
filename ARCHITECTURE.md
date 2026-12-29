# Architecture

What the platform may never do, what it consists of, what happens when a part of it fails, what was decided and what
that costs, and where a change belongs. How a failover works, second by second, is in
[docs/failover.md](docs/failover.md).

## What it may never do

1. **Lose a write that was confirmed**, because one server has died.
2. **Confirm in two places at once.** Two primaries are two truths, and nobody can put them together again.
3. **Let an empty disk win over a full one.** A server that comes back with nothing must not teach the others nothing.
4. **Let one customer reach what belongs to another.**
5. **Delete a database by a slip of the finger.**
6. **Drop all databases because one of them is odd.** Nothing about a single database may stop the work on the others.

Every decision below serves one of these. If nobody can tell who has the data, nobody writes: rather an hour of silence
than a lost order.

## Machines

```text
   this computer: make, uv run dbaas …                                      network 10.79.0.0/24
        │
  ══════╪══════════════════════════╪══════════════════════════╪══════════════════════════════════
     server1 .11                server2 .12                server3 .13          containers with K3s
     Kubernetes, etcd           Kubernetes, etcd           Kubernetes, etcd     any change needs two of three
     operator                                              operator             both work, neither leads
     CloudNativePG              CloudNativePG                                   one works, one waits
     ── shop ──────────────────────────────────────────────────────────────────────────────────────
     carts-0   primary          carts-1   replica          carts-2   replica    Redis, each with a Sentinel
     orders-1  primary          orders-2  replica          orders-3  replica    PostgreSQL
     ── clinic ────────────────────────────────────────────────────────────────────────────────────
```

A customer is a namespace with the label `dbaas.internal/customer`. Each server has a hard limit of 2 GiB of memory,
nothing starts with the computer, and no port is published. The lab has room for three small databases with three
servers each.

## How an order becomes a database

1. `dbaas create` writes an object of the kind `Database` into the customer's namespace. Kubernetes checks it against
   the rules in [`databases.yaml`](deploy/platform/databases.yaml) and refuses what breaks one, whoever sends it.
2. Each operator reads all databases and all their servers once a second. A new order is carried out at once, and an old
   one again every 30 seconds. So whatever is missing comes back, and an operator that dies in the middle of something
   leaves nothing that the next round cannot finish. A test kills it after every single change.
3. For PostgreSQL that is one object for CloudNativePG, which does the rest. For Redis the operator makes the passwords,
   once and never again, an address for each server, and the servers. The first one that the sentinels name becomes the
   primary.
4. The operator writes into the order how the database is. `dbaas list` shows that, and so does `kubectl`.

## When something fails

| What fails | What people notice | What happens by itself | What is left for a person |
| --- | --- | --- | --- |
| The process of a primary | A pause in writing | Another server takes over, or the process is back before that | Nothing |
| A primary hangs, or its server dies or is cut off | A longer pause | Another server takes over. A cut-off PostgreSQL confirms nothing, and a cut-off Redis is stopped | Bring the server back. Its databases stay `Degraded` until then |
| A server hangs, and its network still answers | The longest pause for PostgreSQL | Another server takes over. When it wakes up, its databases follow the others | [Switch it off](docs/failover.md#when-somebody-has-to-decide) |
| A replica | Nothing | It copies what it missed when it is back | Nothing, unless `dbaas list` still says that it [does not follow](docs/failover.md#when-somebody-has-to-decide) |
| A disk | A pause, if it was the primary's | Redis copies everything from the others. CloudNativePG waits: an empty disk may be a mistake | [Give up the disk](docs/failover.md#when-somebody-has-to-decide) of a PostgreSQL server |
| Two servers at the same moment | Nobody can write, and nothing in Kubernetes can change | The last one confirms nothing, and does not take over alone | Bring one of them back. That is enough |
| All servers, and all come back | Nobody can write until they are up again | Every server asks the others who was the primary | Nothing |
| All servers, and the one with the Redis primary stays away | That Redis is `Unavailable` | PostgreSQL goes on with two servers | [Decide which Redis has more](docs/failover.md#when-somebody-has-to-decide) |
| One operator, or the CloudNativePG at work | Nothing | The other operator works already. The other CloudNativePG takes over after 8 seconds | Nothing |
| Both operators | Nothing, until a Redis primary dies: the sentinels choose another one, but the address stays | Kubernetes starts them again | See why they died |
| An operator gets no answer from Kubernetes | Nothing | It gives up after 3 seconds and tries again a second later | Nothing |
| A sentinel does not answer | Nothing | That is a vote less. Two of three are enough | Nothing |
| A customer fills the memory of a Redis | It refuses writes, and throws nothing away | Nothing | Delete something. A larger plan comes with 0.5 |
| The internet | Nothing | All images are on the servers | Nothing |

How long each pause takes was [measured](README.md#what-happens-when-it-breaks).

## Decisions, and what they cost

**Somebody else's operator for PostgreSQL, our own for Redis.** CloudNativePG does what a careful administrator would
do, and nobody writes that again for one cloud. Redis and Sentinel are small enough to do it ourselves, and then every
way to lose a write is one that we have looked at. *The price:* two kinds of failover that somebody has to understand,
and [mistakes](docs/what-the-drills-found.md) that a ready-made operator may have behind it. 0.7 compares the two ways.

**Confirmed means two servers.** A commit waits for the disk of a second one, and Redis says with `WAIT` how many have
it. *The price:* a server that is alone confirms nothing, although it could.

**The orders are in Kubernetes, and nowhere else.** No database of our own that could say something different. *The
price:* whoever loses etcd loses the orders. Snapshots of it are off until 0.2 brings a place for them.

**Two operators that both work, and no leader.** A leader would be one more thing that has to notice its own death, just
when a primary has died. Both do the same, and Kubernetes refuses a change by one that has read an older state. *The
price:* everything is asked twice.

**Look at everything once a second**, instead of waiting for Kubernetes to report changes. A lost report would be a
failover that nobody sees. *The price:* the work grows with the number of databases. For fifty that will be measured in
0.7.

**Every Redis server has an address that never changes**, although its pod gets a new one with every start. Sentinels
remember addresses. *The price:* five services for each database.

**Short leases.** A dead server is noticed after 12 seconds and not after 50. *The price:* a server that is only slow
for that long counts as dead. That costs a failover, and no confirmed write.

**A Redis primary that is cut off stops itself.** Without that rule 1,186 confirmed writes were lost. *The price:* a
Redis that has lost both others does not even answer reads.

**Kubernetes checks an order, not our command line.** So `kubectl` or a program of the customer's own gets the same
answer. The rules are part of Kubernetes and not a service of ours, which could be down. *The price:* they are written
in a language that few people read fluently.

**Databases are on the servers' own disks.** Nothing is shared that could fail for everybody, and it is as fast as the
disk. *The price:* a database cannot move. A server that is gone for good means a copy over the network.

**Redis refuses writes when it is full.** It does not make room by throwing away what nobody asked it to throw away.
*The price:* whoever wants a cache does not get one yet.

**What holds a database together can only go together with it.** As long as a database exists, Kubernetes refuses to
delete its passwords, addresses, settings and the definition of its servers, even to an administrator. The operator
could make them again, but not the same ones, and the servers that are running would not know them. *The price:* whoever
has to do it all the same must take that rule away first. A disk is not protected, because to give up a broken one is
part of a repair.

**A new version of the platform restarts no Redis.** *The price:* new start scripts reach it only when its servers
restart. Doing that one by one comes with 0.5. PostgreSQL is different: if a new version asks CloudNativePG for
something else, or is a new CloudNativePG, that restarts the servers one by one, the primary last.

**Redis 8 and not Valkey**, because that is what customers ask for. Since version 8 Redis can be had under three
licenses. Two of them end this business: one forbids offering Redis as a service, and the other demands the source of
the whole service. The third, the AGPL, asks for the source of a Redis that was changed, and here it is unchanged. *The
price:* a real cloud has to ask its lawyer. The way out would be Valkey, which speaks the same language.

## Left out on purpose

- **Outgoing connections are not limited**, only incoming ones. A customer's program could reach the internet, if a
  customer could start one here.
- **The operator can read every Secret and change every database.** Kubernetes has no rule for "only those that you
  made". So it opens no port and has no disk to write to.
- **Customers cannot be deleted** with the platform. Kubernetes even refuses it by hand until the label is gone.
- **The size of a disk is not enforced.** The lab's disks are folders, so a full one was not tried either. In a real
  cloud they would be volumes.
- **A single Redis that hangs is not restarted.** With three servers the sentinels notice, and with one nobody does
  until there are alerts, in 0.3.
- **Two ways to lose a confirmed write are left**, and both need a primary that hangs and wakes up at the wrong moment.
  With Redis that is the very second in which the others change sides. `WAIT 2` would cover it, and would stop all
  writing whenever any server is missing. With PostgreSQL Kubernetes would have to need more than 40 seconds to give up
  a server. It needs about 25, and a program with a time limit for every answer is safe even then.
- **Nothing switches off a server that hangs.** On a real one that is the task of a watchdog in the hardware, and it is
  the only thing that makes sure that an old primary does not wake up.

## Who may do what

| Who | Can | Cannot |
| --- | --- | --- |
| A customer with their kubeconfig | Order, see, protect and delete their databases, read their passwords | See or start anything else, not even in their own namespace |
| A program in a customer's namespace | Reach that customer's databases, and whatever is outside | Reach the databases of others. Kubernetes answers it, and lets it do nothing |
| The operator | Create and change everything that a database consists of, read all Secrets, and delete a whole database. Kubernetes lets nobody give customers a right that they do not have themselves | Delete a protected database, or a single server, disk or password |
| An administrator with `kubectl` | Everything else | Delete a protected database, a customer, or a part of a database that would not come back |
| Whoever may use Docker on this computer | Everything | |

Nobody chooses a password. The platform makes those of Redis from 192 random bits, CloudNativePG makes those of
PostgreSQL, and etcd keeps both encrypted. PostgreSQL refuses connections without TLS. Redis has no TLS yet, so whoever
can listen on the servers' network can read along.

## What may use what

| Part | May use |
| --- | --- |
| `src/dbaas/core` | Nothing that reads or writes. It turns an order into objects, and what is seen into a state |
| `src/dbaas/kubernetes.py`, `src/dbaas/sentinel.py`, `src/dbaas/exporter.py` | The core, and the network. One file for each thing outside |
| `src/dbaas/operator.py` | All of these. It puts them together, and `src/dbaas/rounds.py` keeps it going |
| `src/dbaas/orders.py`, `src/dbaas/cli.py` | The core and Kubernetes. The customer's side knows nothing of servers |
| `src/dbaas_lab` | Everything. Nothing of the product uses the lab |

A test holds the first and the last line.

## If this changes, change that

| What | Where |
| --- | --- |
| Another plan or version | `src/dbaas/core/model.py` and `deploy/platform/databases.yaml`; an image also in `lab/images.txt`. Tests compare them |
| Another engine | A file beside `src/dbaas/core/redis.py`, a branch in `src/dbaas/operator.py`, the order form, and a writer in `src/dbaas_lab/customer.py` |
| What a customer may do | `src/dbaas/core/customer.py` |
| Another drill | `src/dbaas_lab/drills.py` and the pipeline. A test compares them |
| The lab's network | `compose.yaml` and `src/dbaas_lab/servers.py`. A test compares them |
| Another CloudNativePG | `deploy/cloudnative-pg/kustomization.yaml`, `src/dbaas_lab/up.py`, `lab/images.txt` |
