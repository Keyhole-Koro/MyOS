# MyOS

MyOS implements OS services and desktop policy: filesystem, UI server/DOM,
application discovery and launch, process integration, the IPv4 network stack,
and cleanup. It is the provider of MyStdLib's hosted APIs and the root
`contracts/` consumed by both clients and providers. MyOS implementation code
imports no MyAppFramework module.

The source tree makes each concrete boundary explicit instead of collecting
them under a generic service-adapter layer:

- `src/syscall/`: the OS_CALL registration point and user-memory copy helpers.
- `src/ipc/`: request/reply/event transport between processes and the service task.
- `src/fs/syscall.mln`, `src/proc/syscall.mln`, `src/net/syscall.mln`: domain-local
  syscall endpoints.
- `src/ui/protocol.mln`, `src/shell/protocol.mln`: domain-local wire dispatch.
- The remaining files under `src/ui`, `src/fs`, `src/proc`, `src/net` and
  `src/shell` implement domain behavior and policy without depending on those
  endpoints.

UI and shell code do not import service transport. They expose event-sink
ports; `syscall/router.mln` wires those ports to the process transport during
boot.

The network (`src/net/`) is an IPv4 stack on the MyNet card. The protocol
files (`ethernet`, `arp`, `ipv4`, `icmp`, `udp`, with `endian` and `checksum`)
take frames apart and build them, and touch no device or thread. `net.mln`
holds the address (10.0.0.N/24 from the MAC's last byte), the ARP cache, pings
and UDP ports, and runs the network thread that boot starts when the card's
link is up. The `NET_*` services and their records are in
`contracts/myos/services.contract.mln` and
`contracts/myos/net-args.contract.mln`; the client side is MyStdLib's
`hosted/net.mln`, and the programs `ip`, `ping` and `udp` are in `user/apps/`.
MyComputer's `docs/design/mynet-virtual-nic.md` is the design.

Filesystem operations use the single `FsError` definition in
`contracts/io/fs.contract.mln`. `fs/syscall.mln` copies `Result<T, FsError>` values
across the user-memory boundary without converting errors or `Option::None`
to integer sentinels. Simple operations dispatch directly from its single
`handle()` function; only operations that actually stage buffers have helpers.

Desktop app sources live in `src/apps/` for image packaging, but they are SDK
clients, not part of the MyOS implementation layer. Each is compiled with
MyAppFramework into its own `/apps/*.mbin` process and may import the
app-facing `MyAppFramework/src/*.mln` files plus MyStdLib, but not MyOS
internals. See `system/MyAppFramework/docs/APP_FRAMEWORK.md` for app authoring.
