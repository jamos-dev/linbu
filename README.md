# linbu

Declarative Linux From Scratch (LFS) build automation in Python. It takes a
TOML configuration, builds LFS 13.1-systemd in a disk image, installs a kernel,
GRUB, networking, OpenSSH and a small package database, and boots the result in
QEMU.

The recipes under `recipes/13.1-systemd/` are generated from the LFS 13.1-systemd
book by `tools/import_book.py`. Commands are kept as the book writes them, with
test suites split into steps marked `test = true`.

## Host requirements

- Debian 13 (or a similar Linux host) with `sudo` and about 20 GiB free.
- Python 3.11+.
- LFS host tools and image/QEMU tooling:

```sh
sudo apt install build-essential bison gawk m4 texinfo python3 \
     xz-utils zstd wget curl parted e2fsprogs util-linux \
     qemu-system-x86
```

`linbu doctor` checks these. The build itself must run as root because it creates
loop devices, mounts the image and uses `chroot`.

## Quick start

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .

cp linbu/data/linbu.toml.example linbu.toml
# Optional: set a root password hash
linbu hash-password          # paste root_password_hash into linbu.toml

linbu doctor                 # host checks (sudo helps for root checks)
sudo -E .venv/bin/linbu fetch       # download all sources (no root actually needed)
sudo -E .venv/bin/linbu build       # build the image
linbu qemu                   # boot it with the serial console
```

The first build takes several hours. Every recipe is a resumable unit: after a
failure, fix the problem and run `linbu build` again. Use `linbu status` and
`linbu plan` to see progress, and `linbu umount` if the image is left mounted.

`sudo` needs to preserve the virtualenv (`-E` or an absolute path). Alternatively
install linbu system-wide or run `sudo .venv/bin/linbu ...`.

## Configuration

`linbu.toml` has these sections:

| Section | Purpose |
| --- | --- |
| `[build]` | book version, jobs, tests, strip/cleanup, `$LFS`, workdir |
| `[image]` | disk image path/size, BIOS or UEFI, filesystem |
| `[qemu]` | memory, CPUs, display, KVM |
| `[network]` | DHCP or static networkd configuration |
| `[system]` | hostname, locale, timezone, console, root account, extra users |
| `[ssh]` | sshd port and authentication policy |
| `[kernel]` | Linux version, base config and `CONFIG_*` overrides |
| `[packages]` | file-level package recording and compression |
| `[extras]` | OpenSSH, cURL and Wget from BLFS 13.1-systemd |

Defaults target a BIOS image (`msdos` partition table, ext4, `/dev/vda1`).
UEFI (`boot = "uefi"`, GPT, ESP) is supported by the configuration and GRUB
recipes, but the default and tested path is BIOS. `build.arch` is currently
limited to `x86_64` and the root filesystem to `ext4`; other values are
rejected when the config is loaded.

`image.size` must be at least 20G and defaults to 30G. The LFS book calls 10G
the bare minimum, but linbu keeps the source tarballs, every extracted source
tree and the build directories inside the image, so a 10G image fills up during
chapter 5. Before each stage the build checks the free space in `$LFS` and stops
with a clear error instead of failing halfway through an unpack. An existing
image can be enlarged in place, keeping the build state:

```sh
# edit image.size in the config, then
sudo .venv/bin/linbu image grow [new-size]
```

Growing unmounts the image, extends the partition and runs `resize2fs`; the
next `linbu build` remounts it and resumes where it stopped. Recreating from
scratch with `linbu image create --force` resets the recipe state and starts
over from chapter 5.

The root account is locked unless `root_password_hash` (preferred) or
`root_password` is set. For console access set one of them. For SSH-only access,
leave the root password locked and configure `authorized_keys` plus
`permit_root_login`.

Kernel options are applied with `scripts/config` on top of `defconfig`.
The defaults enable devtmpfs, ext4, virtio block/net, serial console, cgroups
and namespaces, which is enough for the QEMU image. Add options under
`[kernel.options]`.

## Commands

| Command | Description |
| --- | --- |
| `linbu init [path]` | create a config from the packaged example |
| `linbu doctor` | check host tools, root and disk space |
| `linbu fetch` | download and verify all sources |
| `linbu sources` | list missing sources |
| `linbu plan` | show build units and their state |
| `linbu status` | show image, mount and state summary |
| `linbu build` | build the image, resuming completed units |
| `linbu build --from ch8` | reset and rebuild from a chapter/stage |
| `linbu build --only openssl --force` | rerun one recipe |
| `linbu mount` / `linbu umount` | attach/detach the image |
| `linbu shell` | chroot into the image (root) |
| `linbu qemu` | boot the image |
| `linbu image create --force` | recreate and format the image |
| `linbu image grow [SIZE]` | grow the image partition and filesystem in place |
| `linbu clean --state` | forget build state (image is kept) |
| `linbu clean --all --yes` | remove the whole workdir |
| `linbu hash-password` | print a SHA-512 crypt hash for the config |

Useful aliases for `--from`: `ch5`..`ch8`, `extras`, `system`, `kernel`, `boot`,
`finalize`, `host`, `chroot`, `image`.

## Build stages

1. Download and verify sources (LFS `wget-list-systemd` + `md5sums`, plus the
   BLFS extras manifest and a CA bundle). Downloads prefer the LFS package
   mirror (`ftp.osuosl.org/pub/lfs/lfs-packages/<version>/`) and fall back to
   upstream URLs when a mirror is unavailable.
2. Create the raw image, partition it and format the root filesystem.
3. Mount it at `$LFS`, create the `lfs` host user and copy the sources in.
4. Chapters 5 and 6 run as `lfs` with the cross toolchain in `$LFS/tools`.
5. Mount `/dev`, `/proc`, `/sys` and `/run`, fix ownership, and enter the chroot.
6. Chapters 7 and 8, then the BLFS extras.
7. Generate target configuration (fstab, networkd, locale, users, sshd).
8. Build the kernel, install GRUB and write `grub.cfg`.
9. Clean up temporary tools and sources.

Logs are written per recipe to `build/logs/<recipe>.log`.

## Package database

During chapter 8 (and the extras), linbu snapshots installed files with GNU
`find -cnewer`, writes `/var/lib/linbu/packages/<name>/manifest.json` and stores
the files as `files.tar.gz`. The target image contains `linbu-pkg`:

```sh
linbu-pkg list
linbu-pkg info openssl
linbu-pkg files openssl
linbu-pkg verify openssl
linbu-pkg remove openssl
linbu-pkg restore openssl
```

This is a minimal file-ownership database, not a dependency solver. It does not
handle shared files between packages or configuration merging beyond restoring
the recorded archive.

## Booting

`linbu qemu` runs:

```sh
qemu-system-x86_64 -m 2048 -smp 2 \
  -drive file=build/linbu.img,format=raw,if=virtio \
  -netdev user,id=net0 -device virtio-net-pci,netdev=net0 \
  -nographic
```

The serial console is `ttyS0`; log in as `root` with the configured password.
The guest uses DHCP through QEMU user networking. With `[ssh].enabled = true`,
you can forward a host port by adding
`extra_args = ["-nic", "user,hostfwd=tcp::2222-:22"]` (or adjust the `-netdev`
line in `linbu.toml`/CLI as needed) and connect with `ssh -p 2222 root@localhost`.

## Reimporting the book

```sh
python3 tools/import_book.py /path/to/unpacked/lfs-book \
    recipes/13.1-systemd linbu/data/13.1-systemd
```

The importer clears and regenerates the chapter directories, skips commands that
are interactive, upgrade-only, placeholders or handled by linbu (locale,
timezone, network, root password), and splits GRUB's EFI modules into a separate
recipe that only runs for UEFI images.

## Tests

The test suite uses only the standard library:

```sh
python3 -m unittest discover -s tests -v
```

## Limitations

- BIOS/GRUB is the default and tested boot path; UEFI needs OVMF installed.
- The build runs on one image at a time and requires root for mount/chroot.
- No initramfs is built: root filesystem, virtio and devtmpfs are compiled in.
- Test suites are skipped by default (`tests = false`).
- The package database is a manifest of installed files, not a full package
  manager. Installing new packages still means fixing recipes or running the
  build steps manually.
