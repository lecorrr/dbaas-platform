# Changelog

## 0.2.1 (2026-12-31)

A failover does not wait for names any more.

Fixed:

- After a server had died, more than half of the programs that looked up a database did not find it until Kubernetes had
  noticed, for 24 seconds. A question went to any of the three DNS servers, also to the dead one, and whoever asked
  again was sent to the same one again. This was in 0.1.0, too.
- For the same reason a failover of PostgreSQL took up to seven seconds longer with 0.2.0. CloudNativePG looks up its
  plugin for backups before it does anything else.
- Ctrl+C ended every command with a traceback. Now it is one sentence, and an order goes on.

`make measure` goes on after a power cut, and does not begin anew.

## 0.2.0 (2026-12-30)

Backups at a second site, and everything that comes back from there.

- What customers write goes to a second site all the time: PostgreSQL's log within 70 seconds, and Redis' within 15.
  Nobody can delete it there for eight days.
- `dbaas backups` shows what can be restored, also of databases that are deleted. `dbaas restore` brings back any second
  of it as a new database.
- The platform restores the newest backup of every database, by itself and from the one before it with the log, and says
  so when it cannot be read or when the two are not the same.
- A restored database has to show that it has everything before it counts as ready, and begins anew if it does not.
- What Kubernetes knows goes to the second site every five minutes. After all servers are lost, `make rebuild` makes new
  ones, and every database comes back under its old address and with its old password.
- When the second site is slow, silent or gone, no database waits for it, and none gives up its disk to the log.
- Four more drills: `much-at-once`, `second-site-hangs`, `data-deleted` and `all-servers-lost`.
- A new version replaces the servers of existing databases one by one, the primary last, and `make up` ends when all of
  them work again.

Fixed, and all of it was in 0.1.0:

- After a customer had loaded much at once, 600 MB in ten seconds, the next failover of a PostgreSQL left the new
  primary without followers, and nobody could write until somebody repaired it by hand. `make up` takes this away, and a
  database that is already stuck works again.
- A Redis replica that had just copied everything could become the primary before that copy was on its disk. If then all
  servers lost their power, an old state came back, and confirmed writes were gone.
- A PostgreSQL came back empty under its old address when somebody had deleted all of its servers and disks. Now it says
  what has happened, and which backup has the contents.
- A single request that deletes everything of a kind got past the rule that protects the definitions of databases. It
  would have taken all databases of all customers with it.
- A power cut during the first `make up` could leave an empty file where a key belongs, and it never went on from there.

Coming from 0.1.0, `make up` starts all three servers of the lab anew, because each may take 3.5 GiB of memory now and
not 2. The databases stay, and nobody reaches them for about half a minute.

## 0.1.0 (2026-12-29)

The first version.

- A customer orders PostgreSQL 17 or 18 or Redis 8 with one command, on three servers or on a single one, and gets an
  address and a password.
- Both engines survive the loss of any one server without losing a write that was confirmed. PostgreSQL is run by
  CloudNativePG, and Redis by the platform's own operator.
- Customers cannot reach each other's databases, read each other's passwords, or delete a database by mistake.
- Three Kubernetes servers on one computer, and nine drills that break something while customers write and count
  afterwards what is missing.
- `make stop` gives the memory back, `make purge` the disk too.
