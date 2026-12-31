# What the drills found

Every drill ends with the same question: is every write that was confirmed to a customer on all three servers? These are
the cases in which the answer was no, the wait was longer than it had to be, or the drill itself was wrong. All numbers
are from the computer on which this was built, with 4 threads and 16 GiB of memory.

## The old primary that came back

*`server-cut-off`, Redis: 1,186 of 1,978 confirmed writes were gone.*

The server with the primary lost the network. The other two chose a new primary after five seconds, and customers went
on there. When the network was back after 46 seconds, most of what had been written meanwhile was gone at once.

The sentinel on the server that was cut off still took its own Redis for the primary. What it had last heard from the
new one was from before the cut and just after an earlier move, and there it called itself a primary. To that sentinel
it looked like a replica that has been wrong about itself for almost a minute. Sentinel corrects that: it orders such a
server to follow the right primary. It waits eight seconds first, in case there is newer news, but these had long
passed. So it sent the order in the moment in which the network came back, and the new primary threw its data away and
copied the old one.

An old primary that takes no writes is not enough, as long as it is there to be followed. So now it goes away: a loop
beside each Redis stops it when it is the primary, nobody follows it, and nobody else asks for it any more. The others
wait for five seconds before they choose a new one, and by then it is gone. When it starts again, it asks the majority
first who the primary is.

*After that: 0 of 2,448 confirmed writes lost, and 0 in every run since.*

## The server that woke up

*`server-hangs`, PostgreSQL: 24 confirmed writes were gone, and for three minutes nobody could write.*

Every process of the server stood still, and its kernel went on answering the network. So nobody saw a broken
connection. Both replicas gave the primary up after 5 seconds of silence and knocked at the customers' address. That
still led to the old primary, because Kubernetes needs about 25 seconds to give up a server. The kernel there let one of
them in, and it waited for a welcome. PostgreSQL has no time limit for that. The other one became the primary, had no
second server, and could not confirm anything.

Then the server woke up, and the old primary welcomed the replica that had been waiting. So it had its second server
back, and for 1.4 seconds, until it heard that there is another primary, it confirmed what customers had sent it three
minutes earlier. The new primary never saw any of it.

Now a replica stands by a silent primary for 40 seconds. By then the address no longer leads there, and nobody is
waiting at the old primary when it wakes up. The customers' program has a time limit of its own for every answer, so it
is not waiting there, either.

*After that: 0 lost, also with a customers' program without a time limit.* The price is a longer pause than for a server
that is dead.

## The vote that was a lottery

*`two-down`, Redis: all three servers were back after a minute, and nobody could write for six and a half.*

One server had stayed, and its replica had everything. The old primary saw that and left the role to it. So the
sentinels had to elect one of themselves, which then makes that replica the primary. But Sentinel refuses a replica that
lost the primary long before the primary was gone, because it may miss writes. The two that had just started again knew
the primary only as gone since then, and for them the replica had lost it a minute too early. The third one knew better.
Whoever asks for votes first is elected, and every 30 seconds that was one of the other two, eleven times in a row.

Now a sentinel that was there when the primary went asks every 10 seconds. So its turn comes with the second election at
the latest.

The drill had always passed before, because it took the power away for only 20 seconds, and that was just short enough.
Now it is a minute, as it could be in a real power cut. *After that: writing again 32, 33 and 38 seconds after the power
was back.*

## Confirmed by the wrong server

*`planned-move`, Redis: 29 of 2,324 confirmed writes were gone, although nothing was broken.*

Sentinel can move a primary on request. It promotes the replica at once, and tells the old primary only when it sees
that it still calls itself one, up to ten seconds later. In between the old one takes writes. The third server, which
has not been told either, still follows it and confirms them. Then both are told, and both throw them away.

Now nobody writes while the primary changes. The old one is paused for writes, and the move begins when the new one has
everything that the old one had. As soon as the sentinels agree, the old one is told to follow, and customers who are
still connected to it are sent to the new one.

*After that: 0 lost.* The pause ends by itself after twenty seconds, in case the move is interrupted.

## One word that stopped everything

*`primary-dies`: both operators crashed, and Redis had no failover at all.*

CloudNativePG marks a crashed primary as `unhealthy`. The operator knew only `primary` and `replica`, and raised an
error. It did so in the function that reads all pods, so one crashed PostgreSQL took the platform away from every
database of every customer. Kubernetes restarted it, and it crashed again.

A word that it does not know is no role now. More important, pods are read where each database is looked after, and
whatever goes wrong there ends the work on that database only. Two tests hold both.

## The guard that stopped the wrong server, four times

*The loop that is meant for old primaries stopped healthy ones.*

It has to know whether this server is cut off, and that was wrong in four ways before it was right.

1. **It asked the sentinel beside it for the others.** One that has just started knows none, and the script took that
   for "nobody answers". So every new database was stopped once, a second after its first start. There was a test for
   exactly this. But in the test the answer was empty, and the real `redis-cli` prints an empty line for an empty list.
2. **It asked the same sentinel how long it has not heard from them.** In `two-down` two machines come back at the same
   moment. The third had just been made the primary by one of them, and its own sentinel still had old news about both.
   It was stopped 0.3 seconds after it had taken over, and the old primary came back into its role, with whatever a
   power cut had left on its disk.
3. **It asked the others directly.** They were there and had even reached this server. But Kubernetes on this server
   still knew them by the addresses that they had before the power cut.
4. **It believed a single look.** A sentinel that makes a server the primary ends all connections to it except its own,
   and the others are back a tenth of a second later. If the guard looked just then, it saw a primary that nobody asks.
   That stopped 4 of 60 new primaries, and one of them ended the measurements for this page.

Now it asks nobody. Redis itself knows who has asked it something in the last two seconds, and that is the question: not
whom this server can reach, but whether anybody still counts on it. And it has to see that twice, a second apart.

*After that: 0 of 150 new primaries were stopped.*

## The green light that came too early, twice

*`server-cut-off`, PostgreSQL: "Ready, 3 of 3 servers ready", and one of the three was the old primary.*

The network was back, and all three pods were ready. But the old primary's own watch on Kubernetes was still waiting
before its next try, and it took 40 seconds until it heard that there is another one. Until then the platform called the
database whole. The drill believed that, looked for the last writes on that server, and found that it had just been shut
down to copy what it had missed.

Ready pods are not a ready database. The platform now also reads what CloudNativePG says about it, and shows it:
`Degraded, 3 of 3 servers ready; failing over`.

That was not enough. The replica that had taken the last writes of [the server that woke up](#the-server-that-woke-up)
had something that the new primary never got, and so it could not follow it. It tried once a second. Its pod was ready,
CloudNativePG called the cluster healthy, the platform said `Ready`, and the next loss would have stopped the database.
A later version of CloudNativePG notices this, but needs a newer Kubernetes. Until then the operator asks the primary
who follows it: `Degraded, 2 of 3 servers ready; orders-3 does not follow the primary`.

## Nobody could order anything

*`make up` from nothing, then `dbaas create`: refused, and refused again for four minutes.*

How many databases a customer may have is a quota in Kubernetes. Kubernetes looks for new kinds of objects every half
minute. A quota from before it has found "databases" has no number of them, and then Kubernetes refuses every order,
until it counts everything again, which it does every five minutes. Nobody had noticed, because the lab had always been
up for a while.

The operator now recognises such a quota and makes a new one, until it is counted. `make up` defines what a database is
before anything else, and waits until customers can order.

## Waiting for a lease

*`primary-dies`, PostgreSQL: 21.1 s for a process that was running again after one second.*

A primary holds a lease, and nobody else may begin before it has run out. By default that takes 15 seconds. The crashed
process came back at once, but not in the role of the primary, so it waited like everybody else.

With a lease of 8 seconds it was 5.3 s. If the same process dies twice in ten minutes it is 17 s, because Kubernetes
waits before it starts it again, and then another server takes over. [Where these seconds
go](failover.md#where-the-seconds-go).

*`all-servers-lost`, both: three times the new servers worked after 45 seconds at most, and then twice only after 85.*

The copy of what Kubernetes knows has its locks, too, and one of them says which server leads the others. It lasts for
45 seconds after the last sign of life. If the first server had held it, the new one of the same name went on at once.
If it was one of the other two, the new servers waited for one that was gone.

By then everybody who held a lock is gone, so all locks are deleted first. *After that: 40 to 47 seconds, whoever held
it.*

## A primary that nobody follows

*`planned-move`, PostgreSQL: 11.2 s, of which the move itself took 1.5.*

A commit needs a second server. The new primary was ready, but a replica that has lost its primary tries again only
every five seconds, and its first try had come too early. So everything was well, and nobody could write.

The replicas now try every second. *After that: 3 s, sometimes 8.*

## Too much at once

*`much-at-once`, PostgreSQL: a customer had loaded 600 MB in ten seconds. The next failover left the new primary alone,
and nobody could write any more until somebody would have repaired it by hand.*

A replica may be the primary one day, so it keeps a note for each of the others, up to where they have the log.
CloudNativePG brings these notes up to date twice a minute, and PostgreSQL throws one away that falls behind by more
than a quarter of the disk. Otherwise a server that is away for long would fill it. A customer who loads much is faster
than both. At first nothing happens, because on a replica nobody needs the notes. But when it becomes the primary, it
turns away every server whose note is gone, and nobody writes a new one. Then it has no second server and confirms
nothing.

This was in 0.1.0, and all nine drills had passed, because their customers write a few lines at a time.

Now there are no such notes. The primary keeps a quarter of its disk for the log that others may still need, and a
server that has missed more reads it at the second site. A database that is stuck works again after `make up`. *After
that: 19 seconds, like every other death of a primary, and 0 of 2,601 confirmed writes lost.*

## The backup that stood in the way, four times

*`server-dies`, PostgreSQL, with the first version of the backups: no primary for as long as we looked, which was 100
seconds.*

CloudNativePG leaves backups to a plugin, and asks it before it does anything for a database, a failover included. As
the plugin is published, one pod of it serves all servers. When that one is on the server that dies, nobody promotes a
replica until it runs somewhere else. So something that is only there for backups had become the most important program
of all. Now there is one on every server, and each CloudNativePG asks the one beside it, which dies when it dies itself.
*After that: 46 seconds, and 41 without any backups.*

*`planned-move` while the second site hung: nobody could write to PostgreSQL for more than 90 seconds.*

A primary that is told to go delivers the end of its log first. A store that is off refuses at once, and that does no
harm. One that takes the connection and then says nothing keeps the primary waiting, and with it everybody who wants to
write. That patience is built into the plugin. So the platform asks the store once a second, and after two seconds of
silence nobody is led there any more. *After that: 12.5 seconds*, and a drill for it, `second-site-hangs`.

*The same drill, but this time both things happened at the same moment: 67 seconds.*

At first it had waited until nobody was led there any more, and only then told the primary to go. But a replica asks the
second site for the next file of the log before it becomes the primary, and in those two seconds it was still let
through. The program that asks has no option for how long it tries, and by default that is a minute. Now it is three
seconds, and the drill does not wait any more. *After that: 7 to 19 seconds.*

*The plugin itself was frozen, and then the primary died: nobody took over for a minute, and then we let the plugin go
on.*

It was running, its port took every connection, and so Kubernetes called it healthy. CloudNativePG waited for its
answer, and did nothing else for any database. Now Kubernetes asks it something that it has to answer, and starts it
again after 15 seconds of silence. *After that: 23 seconds.*

## Asking the dead one again

*`server-dies`, PostgreSQL: 52.8 s on another computer, where 45.6 had been the longest here. After that it took 45 to
51 s here, too, five times in a row.*

There is a DNS server on every server, so that the loss of one does not take the names away. But a question went to any
of the three, and also to a dead one, until Kubernetes had given that up after 24 seconds. Whoever gets no answer asks
again, and the kernel sends that to the same place, because to it that is still the same conversation. So of 60 programs
that looked up a database in those seconds, 35 did not find it, and most of these were told that there is no such name.

The CloudNativePG that takes over asks as well. It looks for its plugin for backups before it does anything, gives up
after five seconds, which is what one lost question takes, and begins again. When the dead server was out of the way at
last, it could be in the middle of that. And customers of a Redis had a new primary after 8 seconds, but some of them
did not find it for 24.

It had been like that from the beginning, and three runs of each drill were too few to show it.

Now everybody asks the DNS server on the same server, and the others only when Kubernetes knows that this one does not
answer. If it hangs, that takes six seconds. *After that: all 60 found it at once. PostgreSQL was away for 38 to 46
seconds and Redis for 10 to 15, in eighteen runs, three of them without the internet.*

## The pause that grew

*`primary-hangs`, PostgreSQL: customers had been writing again for long, and after three minutes the old primary was
still missing.*

Before Kubernetes starts a process again that has ended several times in ten minutes, it waits: first for 10 seconds,
then for 20, and in the end for five minutes. It does not ask why the process has ended. CloudNativePG ends an old
primary at every planned move, too, to start it again as a replica. So a few moves and a few failures in a row were
enough, and for five minutes the next loss would have stopped the database.

That rule is there for programs that will never work. These servers run databases, and so the pause stays at ten
seconds. *After that: back after 14 to 23 seconds, also the sixth time in a row.*

## What no drill could find

A drill breaks what somebody has thought of. So before the first version everything was read once more, with two
questions: what could a customer do on purpose, and an administrator by mistake?

- **The sentinels' own channel.** They tell each other in a channel of the customer's Redis who the primary is. A
  customer could write there, too, and name a server of their own. The sentinels would have gone there and shown it the
  platform's password. Now a customer writes to no channel whose name begins with an underscore.
- **The password that came back as another one.** What somebody deleted came back within half a minute, and so did a
  password: a new one, which the running servers did not know. Now Kubernetes refuses to delete it as long as the
  database exists, and the operator makes passwords only once.
- **The replica that was preferred too early.** A planned move marked the next primary up to ten seconds before the
  move. If the old one had died just then, the preferred replica would have won, even if the other one had more. Now
  writing stops first, and the mark comes when the next one has everything.
- **The backups that would have worked for nine days.** With each new primary PostgreSQL begins a new timeline, and
  writes once where it comes from. A restore to that timeline by its number wants to read this, and the second site lets
  it expire with everything else. So a primary that is older than nine days would have had backups that nobody can
  restore, and no test runs that long. Now the restore asks for the latest timeline, which does without. That was tried
  with such a file taken away.
- **The restore that ended too early.** Whatever keeps PostgreSQL from fetching the next file of its log, it takes that
  for the end of the log. The second site was silent for 15 seconds during a restore, and the new database said `Ready`
  with 8 of 60 rows. Now a restore waits up to a quarter of an hour for an answer, and has to show how far it has read
  before anybody may use it. *After that: 60 of 60.*
- **The base backup that hung for ever.** The program that makes it uses two processes, and with much log to send at the
  same time they needed 206 MiB of the 192 they may take. The kernel ended one of them, the other waited for it, and no
  base backup came after that. One process is just as fast, and needs 172 MiB of 256.
- **The Redis that had it only in its memory.** A replica that copies everything from the primary has the old files on
  its disk until it has written new ones. It could become the primary before that, and then a power cut would have
  brought the old state back. Now it can only take over once its disk has everything, too.
- **The rule that went by names.** Nobody may delete the definition of what a database is, because all databases would
  go with it. A request that deletes everything of a kind at once carries no name, and so it got through.

## Drills that proved nothing

A drill can pass because it did not break what it says. This happened five times, and each time the number looked good.

- **The server that repaired itself.** In `server-cut-off` the lonely Kubernetes gave up, the container that stands for
  the server restarted, and the rules that cut it off were gone. Now a small first process keeps the server alive and
  only restarts Kubernetes in it, as systemd does on a real machine.
- **The primary that was not there.** In one `server-dies` Redis was away for 0.1 s. It had moved to another server just
  before, because the drill before that one had crashed and left it frozen. Now a drill looks once more where both
  primaries are, right before it breaks something, and repairs what it broke even if it fails.
- **Notes from another day.** A server keeps the logs of deleted pods for a while, and the notes of an old drill were
  taken for those of the new one. Now the number of the drill is part of the pod's name.
- **The wall in front of everybody.** The test that one customer cannot reach the databases of another passed at once. A
  new pod is let through to nothing for up to two seconds, not even to its own databases, and by then the test was over.
  Now both customers knock for ten seconds, and the owner has to get in everywhere.
- **`WAIT` on another connection.** Redis' `WAIT` speaks about the writes of its own connection. A client with a pool
  may ask on another one, which has written nothing, and that says yes at once. The customers' program in the drills now
  uses one connection for both.
