# Changelog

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
