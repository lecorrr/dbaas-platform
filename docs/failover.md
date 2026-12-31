# How a failover works, and where the seconds go

A database has three servers on three machines. One is the primary and takes the writes, the others follow it. When the
primary is gone, somebody has to notice, one of the others has to be chosen, and the customers' address has to lead to
it. Meanwhile an old primary that is still alive somewhere must not confirm anything.

## Who decides

**PostgreSQL.** [CloudNativePG](https://cloudnative-pg.io/) runs it. The primary holds a lease in Kubernetes and renews
it every second. When it is not ready any more, CloudNativePG picks the replica that has received the most, and that one
may only begin after the lease has run out. Kubernetes keeps leases in etcd, on all three servers, and needs two of them
for every change. So there is never a second holder.

**Redis.** The platform runs it, with a Sentinel beside each Redis. Two sentinels have to agree that the primary has not
answered for five seconds. Then they elect one of themselves, which makes the replica with the most data the primary. If
two servers were away, only the sentinel that stayed can tell that its replica has everything, so it asks for votes more
often than the others. Kubernetes is not asked. The operator asks the sentinels once a second who the primary is, and
moves the customers' address when two of them say so.

## What an old primary can still do

It may be cut off, or only have been asleep, and does not know that there is another one.

- **PostgreSQL** answers a `COMMIT` when a second server has it on its disk. So an old primary confirms nothing, as long
  as nobody follows it. A replica that has lost its primary knocks at the customers' address, and that still leads to
  the old one until Kubernetes has given up its server, for about 25 seconds. If the server hangs and its network does
  not, the replica waits there. That is how [24 confirmed writes](what-the-drills-found.md#the-server-that-woke-up) were
  lost. So a replica stands by a silent primary for 40 seconds, and by then the address has moved.
- **Redis** answers at once, before anybody else has the write. That is why a customer who needs to be sure asks with
  `WAIT`, and why a primary without a replica stops taking writes after ten seconds (`min-replicas-to-write`). Both are
  not enough: [1,186 confirmed writes](what-the-drills-found.md#the-old-primary-that-came-back) were lost all the same.
  So there is a third rule. A primary that has no replica, and that fewer than two sentinels have asked anything for two
  seconds, is stopped by a loop beside it, which looks once a second and has to see that twice. The others wait for five
  seconds before they choose a new one, so the old one is gone by then.

When it is back, customers must not read from it either, until it follows the new one. A Redis that calls itself the
primary while the sentinel beside it names another one is not ready. For PostgreSQL the platform believes CloudNativePG:
the database is `Degraded` and not `Ready` as long as that is busy with a failover, even if all three servers answer.
That can take 40 seconds after the network is back, and until then `-ro` can lead to old data.

## When somebody has to decide

Most of the time nobody has to. These are the cases in which a program could only guess, and a wrong guess loses data.

**All machines were off, and the one with the Redis primary does not come back.** The two others may each lack what the
other one has, and after a restart their positions cannot be compared. So both wait, and `dbaas list` says
`Unavailable`. Look at both, and let the one take over that has more:

```bash
docker exec -it dbaas-server2 kubectl exec -it carts-1 -n shop -c redis -- sh
export REDISCLI_AUTH=$(cat /secrets/platform)
redis-cli --user platform dbsize
grep -a '^#TS' /data/appendonlydir/*.incr.aof | tail -n 1
redis-cli --user platform config set replica-priority 1
```

The second number is the time of its last write, in seconds since 1970. The last line is the decision, and it holds for
a minute. The sentinels vote every half minute, and after the next vote customers can write again. It is the same if the
primary does come back, but says in its log that it was stopped before it had everything of the others on its disk. That
one has less than they have.

PostgreSQL needs nobody here: it knows for every server up to where it has the log, and went on by itself with two of
three. Only when the power goes in the middle of a planned move does it wait for the server that was about to take over.

**The disk of a PostgreSQL server is broken**, and the server itself is not. It cannot start, and CloudNativePG does not
throw a disk away by itself. If two others work, delete the broken one, and it comes back as a copy of the primary:

```bash
docker exec dbaas-server1 kubectl delete pvc/orders-2 pod/orders-2 -n shop --wait=false
```

**A PostgreSQL replica does not follow the primary**, and `dbaas list` still says so after some minutes. Then it has
received something that the present primary never got, and can follow nobody any more. The same command makes a new
copy. Not so if it says that the primary does not say who follows it. Then only the question has failed, for example
because the customer has used up all connections, and the copies are fine. It can also have been away for longer than
the primary keeps its log, while the second site was away, too.

**`dbaas list` says `cluster is unrecoverable and needs manual intervention`**, and still names a primary. Then
CloudNativePG has tried seven times to copy the primary to a new server, and has given up after ten minutes.
`kubectl get jobs -n shop` says which one that is, for example `orders-2-join`, and `kubectl logs` why. When the reason
is gone, throw away what there is of that server, and it is made anew. Without its disk the job alone is not enough:

```bash
docker exec dbaas-server1 kubectl delete job,pvc -n shop -l cnpg.io/instanceName=orders-2
```

**A server hangs, and nobody knows for how long.** Both databases go on without it. But programs without a time limit of
their own wait for it as long as it hangs, so switch it off. On a real computer that is the power button, and better a
watchdog that does it alone.

## Where the seconds go

One run of two drills, from the logs of all servers. "Dies" means that the process gets signal 9, or that the machine
loses its power. In the second case that machine also had the part of Kubernetes that watches the servers, and the
CloudNativePG that was at work. The drills arrange that on purpose, because it is the worst case.

| PostgreSQL | The process dies | The machine dies |
| --- | --- | --- |
| Others take over what watched the servers and databases | | 12.0 s |
| The primary counts as gone | 2.3 s | 13.6 s |
| Its lease runs out | 8.3 s | 8.3 s |
| The replica becomes the primary | 0.6 s | 1.9 s |
| The address leads to it | 3.8 s | 4.3 s |
| A second server follows, and commits are confirmed again | 2.1 s | 2.3 s |
| **Together** | **17.0 s** | **42.4 s** |

If the process has not ended before in the last ten minutes, Kubernetes starts it again at once. Then it is back before
its lease has run out, and nobody takes over: 5.3 s. After that Kubernetes waits for ten seconds before it does so.

| Redis | The process dies | The machine dies |
| --- | --- | --- |
| Two sentinels agree that it is gone | 5.2 s | 4.9 s |
| The replica becomes the primary, and the others know it | 1.2 s | 2.1 s |
| The operator has asked them and moved the label | 0.1 s | 0.4 s |
| The address leads there, and the customers are connected | 1.0 s | 5.0 s |
| **Together** | **7.5 s** | **12.4 s** |

The address is moved by the same part of Kubernetes that also watches the servers. When that dies together with the
primary, the address waits until another one has taken over.

All of this is work for the servers that are left, and here they share one computer. When it was busy with a second lab,
PostgreSQL's 42 seconds became 50.

## Settings that are not the default

With every default the machine's death took 68 s instead of 42. These are what changed it:

| Setting | Default | Here | Where |
| --- | --- | --- | --- |
| A server without a report counts as dead after | 50 s | 12 s | [`lab/k3s.yaml`](../lab/k3s.yaml), [`lab/server.sh`](../lab/server.sh) |
| Another one takes over what watches the servers after | 15 s | 8 s | [`lab/k3s.yaml`](../lab/k3s.yaml) |
| etcd elects a new leader after | 5 s in K3s | 1 s, as in etcd itself | [`lab/k3s.yaml`](../lab/k3s.yaml) |
| Another CloudNativePG takes over after | 15 s | 8 s | [`kustomization.yaml`](../deploy/cloudnative-pg/kustomization.yaml) |
| The lease of a PostgreSQL primary | 15 s | 8 s | [`postgres.py`](../src/dbaas/core/postgres.py) |
| A replica tries to reach the primary again after | 5 s | 1 s | [`postgres.py`](../src/dbaas/core/postgres.py) |
| A replica gives up a primary that is silent after | 5 s | 40 s | [`postgres.py`](../src/dbaas/core/postgres.py) |
| PostgreSQL counts as hanging after | 30 s | 15 s | [`postgres.py`](../src/dbaas/core/postgres.py) |
| A process that keeps ending is started again after | up to 5 min | 10 s | [`lab/server.sh`](../lab/server.sh) |
| Sentinel gives up on a primary after | 30 s | 5 s | [`sentinel.sh`](../src/dbaas/pod/sentinel.sh) |
| After an election that led to nothing, a sentinel asks for votes again after | 6 min | 10 s if it saw the primary go, else 30 s | [`sentinel.sh`](../src/dbaas/pod/sentinel.sh) |
| A primary keeps its log for a replica that is away | as long as it takes | up to a quarter of the disk, and the second site has the rest | [`postgres.py`](../src/dbaas/core/postgres.py) |
| Whoever asks the second site for a file of PostgreSQL's log turns back after | 60 s | 3 s | [`postgres.py`](../src/dbaas/core/postgres.py) |
| CloudNativePG asks its plugin for backups | one for all servers | the one on its own server | [`kustomization.yaml`](../deploy/barman-cloud/kustomization.yaml) |
| That plugin counts as hanging after | never | 15 s | [`kustomization.yaml`](../deploy/barman-cloud/kustomization.yaml) |
| DNS servers | 1 | 3, and everybody asks the one on the same server | [`install.py`](../src/dbaas_lab/install.py) |
| Who asks Kubernetes something asks | any server | its own | [`operator.yaml`](../deploy/platform/operator.yaml) |

Shorter is not better for ever. The leases of Kubernetes have to outlast the election of a new etcd leader, or it
restarts itself just when it is needed. The lease of a PostgreSQL primary is also the time in which a primary that hangs
is ended, before there is another one. And a server that is only slow for twelve seconds is treated as dead here. That
costs its databases a failover, and never a confirmed write.

## What still takes long, and why it stays

- **The lease.** A replica counts the eight seconds from when it first looks, not from the last sign of life, because
  clocks of two machines cannot be compared. It is what keeps a second primary away.
- **A server that hangs while its network answers.** PostgreSQL waits for the 40 seconds of its replicas, and Redis is
  much faster. A dead server does not take longer because of that: its connections break within 15 seconds.
- **The address of PostgreSQL.** CloudNativePG first asks every instance how it is, also the dead one, and begins again
  if something has changed meanwhile. That took between two and five seconds. It could be moved from outside, but then
  two programs would decide who the primary is.
