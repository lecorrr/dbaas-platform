# Backups, and what comes back from them

A replica repeats a mistake within a second, and three servers in one room have one roof. So whatever customers write
also goes to a second site, all the time, and every second of the last seven days can come back from there. This page
says what lies there, how the platform finds out whether it is any good, who could destroy it, and what to do on a bad
day.

In the lab the second site is one more container on the same computer. In a real cloud it is another building, and other
people have its keys.

## What goes there, and what can be lost all the same (RPO)

| What | How it gets there | What is lost with all servers, at most |
| --- | --- | --- |
| PostgreSQL's log | Each file as soon as it is full, or a minute after somebody has written into it | The last 70 seconds. After a restart of the primary once the last two minutes |
| Redis' log | A piece every five seconds | The last 15 seconds |
| What Kubernetes knows: orders, passwords, keys | A copy every five minutes, each time from another server | What was ordered in the last five minutes, and in the last ten while a server is off |

A log alone brings nothing back. A restore begins with a copy of everything and reads the log from there up to the
wanted second. PostgreSQL makes such a base backup one minute after the creation, ten minutes later, and then once a
day, or as soon as there are 1,440 files of log behind the last one. Redis makes one whenever it rewrites its log, and
at least once a day.

Not every second can be chosen. `dbaas backups` shows a line for each time without a hole, and these are the holes:

- **A new primary.** The former one may have taken the end of its log with it. So the new one begins with a copy of
  everything, and the time from the last sign of the former one until then is missing: one or two minutes with
  PostgreSQL, and 10 to 30 seconds with Redis.
- **A Redis that begins its log anew.** It does so when it starts again, and so does the program that sends the log. A
  Redis that rewrites its log while the second site is away, or twice within seconds, leaves such a hole, too.
- **More than the second site can take.** When half of the disk of a PostgreSQL is full of log that waits, the platform
  gives up the history as if [the second site were away](#when-the-second-site-is-away).
- **The first minute of a database.** One that is deleted before that leaves nothing.

Only these moments are missing. What was written in them is in the database, and in every moment after them.

## How long a restore takes (RTO)

The [drills](../README.md#what-comes-back-when-it-is-gone) measure it with small databases. A larger one takes as much
longer as its files need to get here. With PostgreSQL the log behind the base backup counts, too. With 300 almost empty
files of it a restore took 86 seconds, and with 100 full ones on top of that 105. The most there can be are 1,440, and
that was not tried.

## Whether they are any good

A backup that nobody has restored is a hope. So the platform restores the newest one of every database, twice: once by
itself, and once from the one before it together with the log in between. Both have to lead to the same data, although
no file of the one is used for the other. With one backup after the other, all of them and the whole log are read that
way, and nobody has to stop writing for it.

For a PostgreSQL it compares the number of rows and a checksum of all of them, table by table, and for a Redis the
number of keys and the checksum that Redis itself makes of them. `dbaas backups` says when that was last done, or
`failed` or `different`, and why. The tests of the lab damage a block on the disk of a database and a byte at the second
site, and smuggle a write past the log, and all three have to be noticed.

What it does not see:

- It does this at most once an hour for each database, and always with the newest backup. A Redis with a new base every
  few minutes has some that nobody has looked at.
- Sequences, large objects and the functions of Redis are not compared, and indexes are not read.
- A database that was deleted in its first ten minutes has only one backup, and so nothing to compare it with.

## When `dbaas backups` has a message

| What it says | What it means | What to do |
| --- | --- | --- |
| `nothing can be restored yet` | The first backup is not there yet. After a minute or two it is | Nothing. If it stays, look at the second site |
| `nothing has arrived since then` | For more than five minutes. The time in `UNTIL` is the last one that can come back | See whether a replica is there, because the platform only counts what one of them has, too. If so, look at [the second site](#when-the-second-site-is-away). In the lab `make status` shows it, and `make up` starts it again |
| `the second site does not take the log, and what is written now cannot be restored` | The history was given up, so that the disk does not fill | The same. It begins anew by itself |
| `the last base backup failed` | The reason follows. The platform tries again every five minutes | Nothing, unless it stays |
| `the last check of a backup has failed` | It cannot be restored, or nobody gets into the copy. With PostgreSQL the name of the bad one follows, and then why | Take it out, as below |
| `a backup is not the same as the one before it with the log` | Both can be read, and one of them is wrong. The table or `keys` follows, with both numbers | Compare that with the living database, and take the wrong one out |
| `no backup was checked for two days` | Most likely there was never enough room for a check | `docker exec dbaas-server1 kubectl logs deployment/backups -n dbaas-system` says why |

A bad backup of a PostgreSQL is taken out of its archive by its name. Then the platform orders a new one within seconds,
and until that is there a restore begins with the one before it. Nothing is deleted:
`dbaas.internal/archive=orders-1df30a2e` instead of the last word puts it back. Only the time of a former primary does
not come back, once the last one of its base backups was taken out.

```bash
docker exec dbaas-server1 kubectl label backup -n shop orders-1df30a2e-261229210639 dbaas.internal/archive-
```

A Redis makes a new one when it rewrites its log, and that can be ordered on the server that `dbaas list` names as the
primary:

```bash
docker exec dbaas-server1 kubectl exec carts-0 -n shop -c redis -- sh -c \
  'REDISCLI_AUTH=$(cat /secrets/platform) redis-cli --user platform bgrewriteaof'
```

If the next one is bad, too, then it is not the backup. Either the disk of the server is broken, or the log lacks
something, and then somebody has to find out what the customer has lost already.

## When the second site is away

Then no customer may notice it. Three things see to that:

1. **Nobody waits for it.** When it has not answered for two seconds, the platform shuts the way there, and whoever asks
   is refused at once. Whoever was on the way already turns back after three. Before that, a planned move of a
   PostgreSQL took [more than 90 seconds](what-the-drills-found.md#the-backup-that-stood-in-the-way-four-times).
2. **No disk fills up.** PostgreSQL keeps its log until it is delivered, and closes a file only once an hour meanwhile.
   When more than a quarter of the disk is waiting, or another server has become the primary, the platform gives up the
   history, and not the database: from then on the log is thrown away, and `dbaas backups` says so before the first
   file is gone. Redis keeps as much as a quarter of its disk, and begins anew after that.
3. **It goes on by itself.** When the second site is back, a new base backup begins a new range, within two or three
   minutes.

Only a restore waits, because it needs something from there. It does so for a quarter of an hour, then it begins anew,
and it goes on like that until everything is there. `dbaas list` says why.

A server of a PostgreSQL that was replaced meanwhile and became the primary is restarted once then, which takes about 17
seconds without writes. And a replica that was away for longer than the log on the disk reaches has to be
[made anew](failover.md#when-somebody-has-to-decide).

## Who could destroy them

Whoever breaks into a platform and wants a ransom deletes the backups first. So the platform cannot do that, and for
eight days neither can anybody else who asks the second site.

| Who has | Can | Cannot |
| --- | --- | --- |
| A customer's kubeconfig | See what can be restored, and restore it into a new database | Read the key, change or delete a backup, or put an old state over a database that is there |
| The key of one customer, for example from a database server that was taken over | Read this customer's backups, and hide one by writing another under its name | Reach the backups of others. Delete anything |
| All of Kubernetes | Read everything, and hide it by writing something else under the same names | Delete anything |
| The administrator of the second site | See names, sizes and times, and bring back what was hidden | Delete anything that is younger than eight days. Read what customers have written, because the key is not there |
| A copy of what Kubernetes knows | See who has ordered what | Read a password or a key without the token of the cluster, unless somebody has written one into a pod. A deleted pod counts, too, until the servers have been restarted |
| The disks of the second site in their hands | Destroy everything | Read what customers have written |

A day after the eight are over, everything goes by itself. The databases send their key with every request, the second
site encrypts with it, and forgets it again.

So everything hangs on two things that belong in a safe, away from these servers: `.lab/cluster-token`, without which
nobody can read the keys of the customers, and `.lab/second-site` with the passwords of the second site.

## A table was deleted

Nobody restores over a database that is there. The old state becomes a new database beside it, and the customer decides
what to take from it. The [customer](for-customers.md#how-to-get-back-what-is-lost) can do all of this alone:

```bash
uv run dbaas backups
uv run dbaas restore orders --as orders-before --to 2026-12-31T14:02:59Z
uv run dbaas uri orders-before
```

The time is the last second that shall be in it, and it needs its zone: `Z`, or `+02:00` in a Ukrainian winter. Then
either the program moves to the new address, or what is missing is copied back, for example with `pg_dump --table`. The
new database has a password of its own. It counts as one of the five that a customer may have.

If the whole database was deleted, take the name in the first column of `dbaas backups`, because there may have been
another one of that name.

## All servers are gone

```bash
make rebuild
```

This makes three new servers, gives them the newest copy of what Kubernetes knew, and orders every database again, each
under its old name, with its old passwords, and with everything that the second site has of it. Customers have nothing
to change, and their kubeconfig stays valid. It can be interrupted at any point and goes on when it is called again.
`make up` refuses to put empty servers in the place of lost ones.

It needs this repository, the second site, and the two things from the safe.

- **If the copy is damaged**, it stops within seconds and says which one to take instead, with `FROM=` and its name.
- **What was ordered or deleted in the last five minutes** has to be ordered or deleted again.
- **A database that was only some minutes old** may not come back, or not with everything. `make rebuild` names it at
  the end, and also what the second site has of it.
- **Until `dbaas list` says `Ready`**, nobody should write into a database. It may turn out that something is missing in
  it, and then it is thrown away and begins anew.

If two servers are lost with their disks and one is left, this is not the way. The last one still knows everything, and
K3s can make a new cluster from it with `--cluster-reset`. That is not automated here and was not tried.

## Left out on purpose

- **The second site is a single container** with a single disk. A real one keeps several copies itself.
- **What came after the last sign of life is not proven to be there.** A restore of everything has to show that it has
  read the log up to the time in `UNTIL`. What came after that is read as well. But if the second site is silent for a
  quarter of an hour just then, nobody notices that it is missing. That can be the last 70 seconds of a database that
  was deleted, and after `make rebuild` ten minutes, because the time is in the copy of Kubernetes.
- **Nothing limits how much a customer may write there.** Whoever has taken over a database server could fill it, and
  then nobody's log arrives any more. A real one would have a limit for each customer.
- **Nobody is called** when a check fails or nothing arrives any more. `dbaas backups` says it, and the alerts come with
  0.3.
- **No single table can be restored**, only a whole database.
- **PostgreSQL's log has no disk of its own.** About half of the disk is for it. With a separate one a rush could never
  take the place of the customer's data, but every server would have two disks that can fail.
