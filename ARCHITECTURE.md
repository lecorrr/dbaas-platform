# Architecture

What the platform may never do, what it consists of, what happens when a part of it fails, what was decided and what
that costs, and where a change belongs. How a failover works, second by second, is in
[docs/failover.md](docs/failover.md), and how a backup is made, checked and restored in
[docs/backups.md](docs/backups.md).

## What it may never do

1. **Lose a write that was confirmed**, because one server has died.
2. **Confirm in two places at once.** Two primaries are two truths, and nobody can put them together again.
3. **Let an empty disk win over a full one.** A server that comes back with nothing must not teach the others nothing.
4. **Let one customer reach what belongs to another.**
5. **Delete a database by a slip of the finger.**
6. **Drop all databases because one of them is odd.** Nothing about a single database may stop the work on the others.
7. **Call something a backup that cannot be restored.**
8. **Let whoever has taken over the platform delete the backups, too.**
9. **Make the databases wait for the second site.** It may be slow, silent or gone.

Every decision below serves one of these. If nobody can tell who has the data, nobody writes: rather an hour of silence
than a lost order.

## Machines

```text
   this computer: make, uv run dbaas …                                             network 10.79.0.0/24
        │
  ══════╪═══════════════════════╪═══════════════════════╪════════════════════════════╪════════════════
     server1 .11             server2 .12             server3 .13                  second site .20
     Kubernetes, etcd        Kubernetes, etcd        Kubernetes, etcd    ───────▶ platform
     operator                                        operator
     CloudNativePG           CloudNativePG           backups
     ── shop ─────────────────────────────────────────────────────────
     carts-0   primary       carts-1   replica       carts-2   replica   ───────▶ shop
     orders-1  primary       orders-2  replica       orders-3  replica   ───────▶ shop
     ── clinic ───────────────────────────────────────────────────────            clinic
```

The three servers are containers with K3s, and any change in Kubernetes needs two of them. Both operators work, and
neither leads. Of the two CloudNativePGs one works and one waits. One program looks after the backups, and if its server
dies, another one is at work half a minute later. A Sentinel runs beside each Redis.

The second site is a container with SeaweedFS, a store that speaks S3. It has a bucket for each customer and one for the
platform, each with a key of its own.

A customer is a namespace with the label `dbaas.internal/customer`. Each server has a hard limit of 3.5 GiB of memory
and the second site one of 512 MiB, nothing starts with the computer, and no port is published. The lab has room for
four small databases with three servers each, two of them PostgreSQL, for the programs that write into them during a
drill, and for the checks of their backups.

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
5. The program for the backups makes an object of the kind `Archive` beside it, which says what of this database can be
   restored. It stays when the database is deleted, until its last backup has expired. `dbaas backups` shows it, and a
   new order can begin with one.

## When something fails

| What fails | What people notice | What happens by itself | What is left for a person |
| --- | --- | --- | --- |
| The process of a primary | A pause in writing | Another server takes over, or the process is back before that | Nothing |
| A primary hangs, or its server dies or is cut off | A longer pause | Another server takes over. A cut-off PostgreSQL confirms nothing, and a cut-off Redis is stopped | Bring the server back. Its databases stay `Degraded` until then |
| A server hangs, and its network still answers | The longest pause for PostgreSQL | Another server takes over. When it wakes up, its databases follow the others | [Switch it off](docs/failover.md#when-somebody-has-to-decide) |
| A replica | Nothing | It copies what it missed when it is back | Nothing, unless `dbaas list` still says that it [does not follow](docs/failover.md#when-somebody-has-to-decide) |
| A disk | A pause, if it was the primary's | Redis copies everything from the others. CloudNativePG waits: an empty disk may be a mistake | [Give up the disk](docs/failover.md#when-somebody-has-to-decide) of a PostgreSQL server |
| Copying a PostgreSQL to a new server, seven times | Nothing. `dbaas list` says that somebody is needed | CloudNativePG gives up after ten minutes. The other two go on | [Throw away what there is of it](docs/failover.md#when-somebody-has-to-decide) |
| The second site, or the way there | Nothing. `dbaas backups` says that nothing arrives | After two seconds nobody is led there any more, and whoever is on the way turns back after three. The databases keep their log, and give up the history before their disk is full | [Bring it back](docs/backups.md#when-the-second-site-is-away). A new history begins by itself |
| The second site, while something is restored | The new database stays `Creating` | It waits for a quarter of an hour. Then it begins anew, and says why, until everything is there | Bring it back |
| What sends the log beside a primary | Open connections notice nothing. A new one to a PostgreSQL waits for 2 to 3 seconds | Kubernetes starts it again. If it dies again and again, there are 10 seconds in between | Nothing |
| The plugin for backups hangs | Nothing, unless a PostgreSQL primary dies just then. That failover takes up to 20 seconds longer | Kubernetes asks it something every 5 seconds, and starts it again when three answers are missing | Nothing |
| A backup turns out to be bad | Nothing yet. `dbaas backups` says `failed` or `different`, and why | It is restored once more at once, and again an hour later. The older ones stay | [Take the bad one away](docs/backups.md#when-dbaas-backups-has-a-message) |
| Somebody deletes a table, or a whole database | Their data are gone, on all three servers | Nothing | The customer [restores it](docs/backups.md#a-table-was-deleted) as it was a second before |
| Two servers at the same moment | Nobody can write, and nothing in Kubernetes can change | The last one confirms nothing, and does not take over alone | Bring one of them back. That is enough |
| All servers, and all come back | Nobody can write until they are up again | Every server asks the others who was the primary | Nothing |
| All servers, and the one with the Redis primary stays away | That Redis is `Unavailable` | PostgreSQL goes on with two servers | [Decide which Redis has more](docs/failover.md#when-somebody-has-to-decide) |
| All servers with their disks | Everything is gone | `make up` refuses to put empty ones in their place | [`make rebuild`](docs/backups.md#all-servers-are-gone) brings everything back from the second site |
| A DNS server hangs | Programs on the same server find no name for 6 seconds. Whoever is connected notices nothing | Kubernetes asks it every 2 seconds. When three answers are missing, the other DNS servers answer in its place | Nothing |
| One operator, or the CloudNativePG at work | Nothing | The other operator works already. The other CloudNativePG takes over after 8 seconds | Nothing |
| Both operators | Nothing, until a Redis primary dies: the sentinels choose another one, but the address stays | Kubernetes starts them again | See why they died |
| The program for the backups | Nothing. The databases go on sending without it | Kubernetes starts it again. It checks once more what it was at | Nothing |
| An operator gets no answer from Kubernetes | Nothing | It gives up after 3 seconds and tries again a second later | Nothing |
| A sentinel does not answer | Nothing | That is a vote less. Two of three are enough | Nothing |
| A customer fills the memory of a Redis | It refuses writes, and throws nothing away | Nothing | Delete something. A larger plan comes with 0.5 |
| The internet | Nothing | All images are on the servers | Nothing. `make up` brings the servers back without it, too. Docker 28 waits two minutes for an answer first |

How long each pause takes was [measured](README.md#what-happens-when-it-breaks).

## Decisions, and what they cost

**Somebody else's operator for PostgreSQL, our own for Redis.** CloudNativePG does what a careful administrator would
do, and nobody writes that again for one cloud. Redis and Sentinel are small enough to do it ourselves, and then every
way to lose a write is one that we have looked at. *The price:* two kinds of failover that somebody has to understand,
and [mistakes](docs/what-the-drills-found.md) that a ready-made operator may have behind it. 0.7 compares the two ways.

**Confirmed means two servers.** A commit waits for the disk of a second one, and Redis says with `WAIT` how many have
it. *The price:* a server that is alone confirms nothing, although it could.

**The orders are in Kubernetes, and nowhere else.** No database of our own that could say something different. *The
price:* whoever loses etcd loses the orders. So a copy of it goes to the second site every five minutes, and an order of
the last five minutes may have to be placed again.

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

**A new version of the platform replaces the servers of each database one by one**, the primary last, and only as long
as all the others are well. CloudNativePG does that for PostgreSQL, and the operator for Redis. *The price:* nobody can
write for about ten seconds, once for each database. Choosing the time of day comes with 0.5.

**The log goes to the second site all the time**, and not only a copy every night. So a table that is dropped at 14:03
comes back as it was at 14:02:59. *The price:* a program beside every server of every database. Beside a PostgreSQL it
may take 256 MiB, as much as the smallest one itself, because it sends base backups and the log at the same time. Beside
a Redis it is 96.

**Redis' log is followed by a program of our own.** Redis 8 can make a copy of itself, but it has no archive for its
log. It writes one for its own restart, though, with the time in it, and [`dbaas_archiver`](src/dbaas_archiver) sends
that on as it grows. *The price:* a thousand lines that nobody else tests. Random orders of failures do that here, and a
check with a real Redis after each backup.

**Every backup is restored by the platform, twice, and compared.** Whether a file is there says little, and whether it
is whole says not much more. *The price:* one more small database for some minutes a day and customer. When there is not
enough room, it goes first.

**A restore makes a new database**, and never writes over one that is there. Whoever restores is in a hurry, and maybe
wrong about the time. *The price:* the program needs the new address, or somebody copies back what is missing.

**A restore of everything has to prove that it is everything.** PostgreSQL takes the first file of its log that it does
not get for the end, and opens. So a restore waits for a quarter of an hour when the second site is silent, and after
that the operator looks whether the last file was read that must be there. If not, it throws the new database away and
begins anew. *The price:* it can take longer than somebody in a hurry wants to wait. They can order a moment before the
end.

**A Redis replica cannot take over before everything that it has is on its own disk.** After a full copy Redis has the
new data in its memory and the old ones on its disk, until it has written its log anew. *The price:* for some seconds
there is one candidate less.

**Nobody can delete a backup for eight days**, not even the administrator of the second site. *The price:* what was
written by mistake takes room for nine days, and so does a database that was deleted.

**When the second site does not answer, the platform shuts the way there**, for all at once. Each program has a patience
of its own, and some have none. *The price:* what is written meanwhile gets there later, and if it is too much, not at
all. And one program on one server decides for all of them.

**Three seconds for whoever is on that way already.** What sends and fetches the log of a PostgreSQL has no option for
it, and tries for a minute. So the platform gives it a file that Python runs before every program (`patience` in
`src/dbaas/core/postgres.py`). With it a failover takes no longer either when the program that shuts the way has died
together with the primary. *The price:* it changes a value inside somebody else's library. Another version may keep it
elsewhere, and then only a test in the lab says so.

**No notes about the replicas.** A primary keeps a quarter of its disk for the log that they may still need, and one
that has missed more reads it at the second site. Notes, which PostgreSQL calls replication slots, were [the way to a
database that nobody could write to](docs/what-the-drills-found.md#too-much-at-once). *The price:* if the second site is
away for long as well, such a replica has to be copied anew by hand.

**Redis 8 and not Valkey**, because that is what customers ask for. Since version 8 Redis can be had under three
licenses. Two of them end this business: one forbids offering Redis as a service, and the other demands the source of
the whole service. The third, the AGPL, asks for the source of a Redis that was changed, and here it is unchanged. *The
price:* a real cloud has to ask its lawyer. The way out would be Valkey, which speaks the same language.

## Left out on purpose

- **Outgoing connections are not limited**, only incoming ones. A customer's program could reach the internet, if a
  customer could start one here.
- **The operator can read every Secret and change every database.** Kubernetes has no rule for "only those that you
  made". So it opens no port and has no disk to write to. The program for the backups is another one with fewer rights:
  it reads Secrets and starts pods only in the namespaces of customers, and cannot change a database.
- **Customers cannot be deleted** with the platform. Kubernetes even refuses it by hand until the label is gone.
- **The clocks of the servers have to agree within a second.** The second that somebody restores to is that of the clock
  of the primary at that time. In a real cloud NTP sees to that. Here the servers share one clock, so a wrong one was
  not tried.
- **Only `make up` renews certificates**: that of the second site, and those between CloudNativePG and its plugin. They
  are good for a year, and nobody says so when it is over. Without them no PostgreSQL would get a new primary.
- **The size of a disk is not enforced.** The lab's disks are folders, so a full one was not tried either. In a real
  cloud they would be volumes. What the platform does before one is full goes by the number of files, and that was
  tried.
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
| The operator | Create and change everything that a database consists of, read all Secrets, and delete a whole database. Kubernetes lets nobody give customers a right that they do not have themselves. It throws away a PostgreSQL that nobody could use yet | Delete a protected database, a password, the key to a customer's backups, or a server, a disk or the definition of a database that is in use |
| The program for the backups | Order backups, restore them into something of its own, read Secrets in the namespaces of customers, and shut the way to the second site | Change or delete a database, or anything that has arrived at the second site |
| An administrator with `kubectl` | Everything else | Delete a protected database, a customer, the key to a customer's backups, or a part of a database that would not come back |
| Whoever may use Docker on this computer | Everything | |

Nobody chooses a password. The platform makes those of Redis from 192 random bits, CloudNativePG makes those of
PostgreSQL, and etcd keeps both encrypted. PostgreSQL refuses connections without TLS. Redis has no TLS yet, so whoever
can listen on the servers' network can read along. To the second site everything goes over TLS, and
[docs/backups.md](docs/backups.md#who-could-destroy-them) says who may do what there.

## What may use what

| Part | May use |
| --- | --- |
| `src/dbaas/core` | Nothing that reads or writes. It turns an order into objects, and what is seen into a state |
| `src/dbaas/kubernetes.py`, `src/dbaas/sentinel.py`, `src/dbaas/exporter.py`, `src/dbaas/reports.py`, `src/dbaas/connection.py` with `src/dbaas/marks.py` and `src/dbaas/contents.py` | The core, and the network. One file for each thing outside, and PostgreSQL has three |
| `src/dbaas/operator.py`, and `src/dbaas/backups.py` with `src/dbaas/archives.py`, `src/dbaas/checks.py` and `src/dbaas/door.py` | All of these. They are two programs that put them together, and `src/dbaas/rounds.py` keeps them going |
| `src/dbaas/orders.py`, `src/dbaas/cli.py`, `src/dbaas/disaster_recovery.py` | The core and Kubernetes. The customer's side knows nothing of servers |
| `src/dbaas_archiver` | Nothing of the rest. It runs beside every Redis, and each of them starts anew when it changes |
| `src/dbaas_lab` | Everything. Nothing of the product uses the lab |

A test holds the first line and the last two.

## If this changes, change that

| What | Where |
| --- | --- |
| Another plan or version | `src/dbaas/core/model.py` and `deploy/platform/databases.yaml`; an image also in `lab/images.txt`. Tests compare them |
| Another engine | A file beside `src/dbaas/core/redis.py`, a branch in `src/dbaas/operator.py`, the order form, and a writer in `src/dbaas_lab/customer.py` |
| What a customer may do | `src/dbaas/core/customer.py` |
| Another drill | `src/dbaas_lab/faults.py`, or `src/dbaas_lab/losses.py` if only a backup helps, and the pipeline. A test compares them |
| How long backups stay | `KEPT` in `src/dbaas/core/archive.py`, and the days in `src/dbaas_lab/second_site.py` |
| Another second site | `deploy/platform/second-site.yaml` leads there, and `src/dbaas_lab/second_site.py` does what its administrator would |
| The lab's network | `compose.yaml`, `src/dbaas_lab/servers.py`, `src/dbaas_lab/second_site.py` and `deploy/platform/second-site.yaml`. A test compares them |
| Another CloudNativePG, or its plugin for backups | `deploy/cloudnative-pg/kustomization.yaml`, `deploy/barman-cloud/kustomization.yaml`, `src/dbaas_lab/install.py`, `lab/images.txt` |
