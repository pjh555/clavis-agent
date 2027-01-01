# 文件补丁与受控命令

补丁预览只读。通过 Harness 应用补丁或执行命令时，调度器独占工作区，并按当前动作单独审批。工具目录中的权限和参数会在执行前再次检查。直接调用底层 Local 适配器的程序必须自行实现上层授权。

## 对单个文件应用精确补丁

开启 `permissions.files_read` 和 `permissions.files_write`。下面的调用会把工作区现有文件中的一段原文替换成新文本。

```bash
./bin/clavisctl call apply_patch '{"path":"note.txt","old_text":"进度 30%","new_text":"进度 50%"}'
```

- 使用相对路径，文件必须是最多 8 MiB 的普通 UTF-8 文本文件。路径不允许经过符号链接，不修改带硬链接的文件。
- `old_text` 必须非空且只匹配一处。重叠匹配同样视为歧义。用前后的文字或换行符缩小范围。空的 `new_text` 表示删除匹配片段。每段最多 256 KiB。
- 工具在同一目录写临时文件，复查原文件设备号、inode、大小与变更时间，保留普通权限位，再重命名并同步目录。若其他进程同时修改文件，最后一次检查与重命名之间仍可能有竞争，建议只让一个运行时管理工作区。替换文件不保留原 inode、扩展属性和所有者信息。
- `write_file`、`create_document`、`apply_patch` 发布后都会重新读取文件并进行完整字节比较。若返回 `verified=false`，请先核对磁盘内容。`apply_patch` 一次只修改一个文件。需要一起修改多个文件时使用下面的批量接口。

## 预览与应用多文件补丁

1. 把同样格式的 `path`、`old_text` 和 `new_text` 对象组成 `edits` 数组，交给 `preview_patch_set`。预览会核对整组变更并返回 `base`、涉及的文件和行号。不会写文件。
2. 保留原 `edits`，附上预览返回的 `base`，调用 `apply_patch_set`。一次审批覆盖整组修改。执行器重新核对原文件内容、权限和预期结果。遇到 `stale` 时需要重新预览。
3. 确认结果为 `status=applied` 且 `verified=true`。执行中失败时仅对仍符合预期的已写文件尝试恢复。`rolled_back` 表示恢复成功，`uncertain` 表示需要核查磁盘现状。多文件依次发布，其他进程可能看到中间结果，进程崩溃时也无法保证自动回滚。

每批 1 至 16 处修改，最多 8 个文件。每处原文应在原文件唯一匹配，同一文件的匹配范围不能重叠。请求最多 256 KiB，原文件合计最多 16 MiB。请使用规范化的相对路径。接口使用逐段文本替换，不解析 unified diff。

## 配置命令

默认禁用进程任务。以下示例将两个固定任务合并到宿主配置，重启后生效。程序只接受配置文件给出的绝对路径和参数数组，模型只提交任务名。

```json
{
  "permissions": {"commands": true, "files_read": true, "files_write": true},
  "execution": {
    "enabled": true,
    "sandbox": "bubblewrap",
    "commands": {
      "inspect": {"program": "/usr/bin/wc", "args": ["-c", "note.txt"], "timeout_secs": 5},
      "check": {"program": "/usr/bin/grep", "args": ["-Fq", "进度 50%", "note.txt"], "check_only": true}
    }
  }
}
```

```bash
./bin/clavisctl call run_command '{"name":"check"}'
./bin/clavisctl pending
./bin/clavisctl approve TASK_ID APPROVAL_ID
```

任务名仅接受英文字母、数字、下划线和短横线，最长 64 字节。每个配置可声明 1 至 64 项，单个任务最多 64 个参数，每个参数最多 4096 字节，参数合计最多 32 KiB。默认 15 秒超时，可设为 1 至 40 秒。命令工具不能在请求中更改参数、工作目录、环境或运行模式。宿主需审核配置、二进制和项目内的构建脚本。请将可执行文件和配置文件放在工作区外，并保护它们免受未授权写入。切换配置或重启后旧的命令审批需要重新确认。

| 执行方式 | 边界 |
| --- | --- |
| `bubblewrap`，默认 | 需要 Linux 上的 /usr/bin/bwrap、相应命名空间和挂载权限。工作区目录描述符挂载至 /workspace，程序须位于 /usr。系统程序与库只读，使用临时 /tmp、独立网络等命名空间。启动隔离失败会报错或返回非零退出状态，绝不自动降级 |
| `isolated_cargo` | Linux x86-64 非特权账户下的离线 Cargo 测试。选中源码、工具链和可选依赖均只读，构建与测试在私有挂载、进程和网络命名空间中运行 |
| `seccomp_stdin` | 仅 Linux x86-64。单个快照文件经标准输入交给固定的静态检查器。拒绝按路径打开文件、文件映射、写文件、网络套接字和子进程 |
| `seccomp_readonly` | 仅 Linux x86-64，需显式指定。只接受 `check_only=true` 的可信单进程检查程序。限制写入、网络、创建进程和资源消耗。仍可读取当前账户能访问的文件 |
| `seccomp_rustc` | 仅 Linux x86-64。固定 rustc 元数据检查和临时副本。允许编译线程，禁止创建网络套接字和子进程。仅限可信输入，仍能访问主机文件 |
| `landlock_rustc` | 在上述编译限制之上，要求内核按路径约束文件访问。缺少 Landlock 时拒绝运行 |
| `trusted` | 需显式指定。以当前系统用户权限直接运行，工作目录固定为已打开的工作区。进程仍可能访问主机文件和网络。仅用于完全信任的本地程序、参数和输入 |

未启用快照时，`bubblewrap` 和 `trusted` 下的命令可以读写工作区。审批时需单独考虑命令自身的权限，禁用其他文件工具不会限制程序。所有模式均无交互终端和任意 Shell，子进程环境从空环境开始设置固定 PATH、LANG，`bubblewrap` 还设置临时 HOME。标准输出、标准错误各保留开头 32 KiB，剩余数据持续读取后丢弃。工具输出可能进入模型请求，避免配置会打印凭据的任务。非零退出码会返回 `verified=false`。进程收到信号时 `exit_code` 可能为空。超时或取消时终止同一进程组的子进程，已产生的外部副作用无法回滚。退出码为零仅表示程序报告成功，业务结果可另用只读工具检查。

## 在临时源码副本中检查构建

可给单个检查配置添加 `snapshot`。下面的程序路径以系统安装的 rustc 为例，要求在部署机上确有该文件。每次 `run_command` 仍需批准，模型只能提供检查名称。

```json
{
  "permissions": {"commands": true, "files_read": true},
  "execution": {
    "enabled": true,
    "sandbox": "bubblewrap",
    "commands": {
      "rust_check": {
        "program": "/usr/bin/rustc",
        "args": ["--edition=2024","--crate-type=lib","--emit=metadata","checks.rs"],
        "snapshot": ["checks.rs","packs.rs","balance.rs"],
        "check_only": true,
        "timeout_secs": 20
      }
    }
  }
}
```

- `bubblewrap` 和 `trusted` 可以选择启用 `snapshot`，两个 rustc 编译后端、`isolated_cargo` 和 `seccomp_stdin` 必须启用。配置快照时必须启用文件读取、命令执行和 `check_only`。需要可写的独立 `/tmp`、`/proc` 与 `/usr/bin/prlimit`。缺少隔离能力时拒绝执行，不自动改用其他后端。
- 使用 1 至 64 个互不包含的规范相对路径。目录会递归复制全部内容，包括隐藏文件。请只列出构建必需的输入，例如 `["Cargo.toml","Cargo.lock","src"]`。不接受工作区根目录、保留的 `.clavis-` 临时文件、跨挂载点、软链接、硬链接或特殊文件。相对路径深度最多 12 层，最多遍历 1024 项，单文件上限 8 MiB，全部内容上限 32 MiB。
- 受信任模式会把工作目录、HOME 和 TMPDIR 指向临时树，Bubblewrap 模式仅把副本挂入 `/workspace`，并使用命名空间内的临时 HOME。两者均设置 `CARGO_NET_OFFLINE=true`。CPU 时间上限与超时秒数相同，单个普通输出文件上限 64 MiB，最多打开 512 个描述符，禁止核心转储。墙钟超时包含复制和复查。构建物不会被同步回工作区，正常完成后删除临时目录，取消和超时时尝试清理。强制终止宿主可能留下临时文件。
- `trusted` 只适用于信任程序、参数和项目输入的环境。它仍可访问同账户可见的绝对路径和网络，Cargo 离线设置无法限制其他程序。资源限制也不提供整个进程树的总磁盘或内存配额。涉及不可信代码时应使用经验证的隔离环境。
- 返回值 `snapshot` 包含 `backend`、`files`、`bytes`、`source_sha256` 和 `unchanged`。运行结束后重新读取原始输入并核对摘要。发现变化或无法复查时返回 `status=stale`、`verified=false` 和空的 `exit_code`，丢弃过期诊断。摘要只验证所选输入的路径、内容及所有者执行位，不能替代文件系统级原子快照。仍建议避免多个进程同时修改工作区。

运行 `cargo test --locked -p clavis-local --test execution snapshot` 可以验证真实 Rust 编译器、路径边界、输入变化、取消清理和隔离失败处理。需要 PATH 中有 rustc 1.85 或以上版本。

## 运行离线 Cargo 工作区测试

`isolated_cargo` 适合可以在有限资源下从头构建并执行测试的小型工作区。它会运行测试、构建脚本和过程宏，批准前需审核源码及依赖。模型只能调用指定的检查名。`program` 请填入 `rustc --print sysroot` 对应的 `bin/cargo` 绝对路径，要求相邻的原生 `rustc` 和完整的 Rust 库。参数与顺序固定为下列值。

```json
{
  "permissions": {"files_read": true, "commands": true},
  "execution": {
    "enabled": true,
    "sandbox": "isolated_cargo",
    "commands": {
      "cargo_test": {
        "program": "/opt/rust/bin/cargo",
        "args": ["test", "--workspace", "--frozen", "--offline", "--all-targets", "--jobs", "1"],
        "check_only": true,
        "snapshot": ["Cargo.toml", "Cargo.lock", "src", "crates/math"],
        "timeout_secs": 40
      }
    }
  }
}
```

选中根目录的 `Cargo.toml`、`Cargo.lock`、工作区各成员和测试所需资源。锁文件必须与清单匹配。快照根目录不能含有 `.cargo`。可直接使用快照内的路径依赖。没有在线下载或宿主 Cargo 缓存，缺少依赖时测试失败。

### 预置 crates.io 依赖

宿主可在审核依赖后，单独准备专供本项目使用的 `cargo vendor` 目录。在对应命令对象中添加 `"vendor_dir":"/opt/clavis/vendor-billing"`。仅该模式接受此字段。目录须为规范绝对路径，与工作区互不包含，没有组或其他用户写权限。根下的 1 至 4096 个条目必须均为普通目录，且每个目录的 `Cargo.toml` 和 `.cargo-checksum.json` 均为普通文件。

运行时将整个目录只读挂载到 `/vendor`，在私有 Cargo 主目录挂载固定的 crates.io 来源替换配置。运行前后核对根目录的设备号、inode 和 ctime。该检查无法发现所有内部文件改写。宿主需保证整个目录及父路径可信且不可被其他程序替换，更新依赖后重载配置。请勿把凭据或无关项目放进依赖目录。选中源码的 `source_sha256` 不包含工具链或外部依赖。

### 隔离与限制

- 需支持用户、网络、PID、IPC、UTS 和挂载命名空间的 Linux x86-64，以及 seccomp、可封印内存文件和 `/proc`。实测工具为 Bubblewrap 0.12.0、util-linux 2.41.5、Rust 1.101.0。需要 `/usr/bin` 下的 `bwrap`、`prlimit`、`setpriv`、`unshare`、`cc`、`ld` 及 Debian 风格的 `/usr/lib/x86_64-linux-gnu`、`/usr/lib64`、`/usr/lib/gcc`、`/usr/libexec/gcc`。要求宿主以非 root 的专用普通账户运行。环境不具备这些条件时检查失败，不会改用 `trusted`。
- 宿主先施加资源上限、设置 `no_new_privs` 并创建独立的用户与空网络命名空间。Bubblewrap 创建独立的挂载、PID、IPC、UTS 视图，移除能力并安装系统调用白名单。允许编译器派生进程、使用管道和匿名 Unix 套接字对，禁止创建外部套接字、挂载和创建新命名空间。
- 进程能读取 `/workspace` 的选中输入、指定工具链与系统链接库、私有 PID 视图下的 `/proc`、少量基本设备和可选的 `/vendor`。挂载根和源码只读。每次调用创建 256 MiB 的临时文件系统，放置 HOME、Cargo 主目录、临时文件和编译产物。检查完成后丢弃所有构建产物。依赖额外的系统工具、头文件、网络或在源码树内写文件的项目可能失败。
- 墙钟时间上限为 `timeout_secs`，最长 40 秒。单进程 CPU 秒数上限与其相同，虚拟地址空间 2 GiB，最多打开 512 个描述符，单文件 64 MiB，禁用核心转储。另设 `RLIMIT_NPROC=128`，按真实用户计入进程和线程。上述限制没有提供整个进程树的内存与 CPU 总配额。建议另用 cgroup 设置总资源预算。
- 输出和测试报告来自项目进程，本身不保证测试完备或结论可信。若测试需要访问宿主资源或未审核的依赖，请先在独立的受控构建环境评估。该模式不提供多租户隔离。

部署机可运行以下测试，检查双包工作区、离线依赖、错误退出码、目录替换、网络和只读挂载。

```bash
cargo test --locked -p clavis-local --test execution cargo:: -- --include-ignored
```

## Rust 单库编译检查

上面的 `rust_check` 也可以选用 `landlock_rustc` 或 `seccomp_rustc`。两个后端仅支持 Linux x86-64，需要 `/usr/bin/prlimit`、支持 `--seccomp-filter` 的 `/usr/bin/setpriv`、内核 seccomp 和可封印的内存文件。宿主应使用专用低权限账户，保护好编译器和库目录。将示例中的 `program` 换为本机 `rustc --print sysroot` 所在目录下 `bin/rustc` 的绝对路径。

- 配置必须包含 `check_only=true` 和 `snapshot`。只接受四个固定参数，依次为 `--edition=2021` 或 `--edition=2024`、`--crate-type=lib`、`--emit=metadata` 和快照内的相对 `.rs` 入口文件。仅允许路径以 `bin/rustc` 结尾的原生 ELF 程序。路径和文件头检查无法证明编译器可信。请勿传入脚本包装器、响应文件、额外编译选项、Cargo 任务或第三方过程宏。
- 检查会执行编译期断言，生成的元数据随副本丢弃，不调用链接器，也不运行生成的项目程序。子进程清空继承的环境变量，再设置固定 `PATH`、`LANG` 和临时 `HOME`、`TMPDIR`。虚拟地址空间上限 2 GiB，最多 256 个描述符，单个文件上限 64 MiB，禁止核心转储。CPU 秒数上限等于 `timeout_secs`。
- Rust 生成系统调用白名单。内核允许同一进程内的编译线程，拒绝创建子进程和网络套接字。加载编译器必须允许 `execve`，程序仍能以现有权限替换进程映像。过滤器不校验编译器的身份，也不提供对恶意编译器的全面保护。
- `seccomp_rustc` 仍允许以当前账户权限读写主机路径。源码中的 `include_str!` 和 `include_bytes!` 可能读取快照外的文件，诊断文本也可能被发往模型。此后端仅适用于信任编译器、项目及其所有输入的场景。
- `landlock_rustc` 要求启用 Landlock 的内核支持 ABI 3 或更高版本，同时 `setpriv` 支持 `--landlock-access` 和 `--landlock-rule`。它对临时树放开读写，对编译器及其库、系统库目录放开只读和执行，并允许读取 `/etc/ld.so.cache`。系统路径中仍可能有可读数据。工作区须与库目录分离。Landlock 不隐藏全部文件元数据。内核、策略或工具不兼容时拒绝启动，不会改用其他后端。

在源码目录验证当前主机。

```bash
cargo test --locked -p clavis-local --test execution compiler:: -- --include-ignored
```

测试使用真实 rustc 编译成功与失败样本，并在受相同 seccomp 约束的独立进程内检查线程、网络、子进程和资源限制。若主机不提供 Landlock，测试仅确认严格后端拒绝运行。部署需要 Landlock 的实例前，请在目标主机执行下面的强制验证。只有成功编译快照内源码并拒绝读入快照外的测试文件才通过。

```bash
CLAVIS_REQUIRE_LANDLOCK=1 cargo test --locked -p clavis-local --test execution compiler::landlock -- --include-ignored
```

## 仅从标准输入读取单个快照

当检查只需要一个文件，例如验证导出的文本格式，可以显式选择 `seccomp_stdin`。它只运行宿主审核过的静态 Linux x86-64 检查器。此模式不需要 Landlock、Bubblewrap 或 setpriv。需要 `/usr/bin/prlimit`、seccomp 过滤器、可执行且可封印的内存文件，以及允许子进程访问宿主已打开描述符的 `/proc`。条件不足时检查失败，不会切换到其他模式。

下面的示例检查 `state.txt` 是否仅包含 `ready` 一行。把这段代码保存为工作区外的 `check_state.rs`。

```rust
use std::{io, process::ExitCode};

fn main() -> io::Result<ExitCode> {
    let state = io::read_to_string(io::stdin())?;
    if matches!(state.as_str(), "ready" | "ready\n") {
        Ok(ExitCode::SUCCESS)
    } else {
        eprintln!("expected a single ready line");
        Ok(ExitCode::FAILURE)
    }
}
```

在宿主上执行 `rustc --edition=2024 -C target-feature=+crt-static -C strip=symbols check_state.rs -o check_state`，将产物放到受保护的工作区外目录。把配置中的 `program` 改为实际绝对路径。

```json
{
  "permissions": {"commands": true, "files_read": true},
  "execution": {
    "enabled": true,
    "sandbox": "seccomp_stdin",
    "commands": {
      "check_state": {
        "program": "/opt/clavis/check_state",
        "snapshot": ["state.txt"],
        "check_only": true,
        "timeout_secs": 5
      }
    }
  }
}
```

- 宿主固定程序、参数和一个规范化的相对路径。输入必须是单链接的普通文件，最大 8 MiB。宿主从已打开的工作区读取内容，将封印的内存文件交给标准输入，工作目录为 `/`。检查结束后核对源摘要。来源变化或无法复查时清空旧诊断并标记 `stale`。
- 检查器必须是无需 ELF 解释器的原生可执行文件。拒绝脚本、动态加载的程序、硬链接、设置了 setuid 或 setgid 的文件以及同组或其他用户可写的文件。宿主持有检查器描述符，启动前复查设备号、inode 和 ctime。请保护好程序及其上级目录，避免同一账户并发修改。更新检查器后需重载配置。
- 构建时为 Linux x86-64 目标单独编译并嵌入 `crates/local/launcher.rs`。独立的 Rust 启动进程用一处 `prctl` FFI 设置父进程死亡信号、禁止获取新权限并安装系统调用过滤器。过滤器装载失败时直接退出。检查器的文件读取限于描述符 0，写入限于标准输出和错误管道。拒绝按路径打开文件、查询文件元数据、遍历目录、映射文件、创建网络套接字和派生进程。地址空间上限 1 GiB，最多 128 个描述符，禁止核心转储，CPU 秒数与墙钟超时相同。
- 启动进程必须能通过 `execve` 加载检查器。检查器仍能在同一过滤策略下替换进程映像，读取部分系统信息，也可以把输入打印到会进入模型的输出中。请仅配置可信、单线程、无需外部文件的检查器。此模式不适合执行任意代码、Cargo、rustc 或解释器。

在部署机运行以下测试。它用真实静态程序检查标准输入和退出码，验证工作区内外的路径读写、网络与子进程均被拒绝，也检查输入失效、程序替换和非法过滤器的处理。

```sh
cargo test --locked -p clavis-local --lib --test execution stdin -- --include-ignored
```

## 用 seccomp 运行只读检查

需要 Linux x86-64、已挂载的 `/proc`、内核 seccomp 过滤器、可封印的内存文件，以及 `/usr/bin/prlimit` 和支持 `--seccomp-filter` 的 `/usr/bin/setpriv`。已在 util-linux 2.41.5 上实测。检查模式由宿主配置，模型只能选择固定任务名。以下示例可用于只有一行 `ready` 的 `state.txt`。

```json
{
  "permissions": {"commands": true},
  "execution": {
    "enabled": true,
    "sandbox": "seccomp_readonly",
    "commands": {
      "ready": {
        "program": "/usr/bin/grep",
        "args": ["-Fxq", "ready", "state.txt"],
        "check_only": true,
        "timeout_secs": 5
      }
    }
  }
}
```

- Rust 生成系统调用白名单并封印在内存文件中。启动工具在执行目标程序前设置 `no_new_privs`、资源上限及过滤器。内核拒绝加载或依赖缺失时，程序启动失败，不会切换到 `trusted`。
- 限制包括只读打开文件、仅允许向标准输出和标准错误管道写入、禁止创建网络套接字、禁止新进程与线程。CPU 秒数上限等于 `timeout_secs`，另设相同的墙钟超时。虚拟地址空间最多 1 GiB，文件描述符上限 128，普通文件写入长度及核心转储上限为零。
- 该模式适合已审核的 `grep`、`wc` 等命令。程序仍可访问同账户可读的主机文件，也可在相同限制下替换自己的进程映像。请使用低权限专用账户，避免处理不可信程序、解释器脚本、包含敏感信息的路径或符号链接。需要限定可读路径或运行构建脚本时，请配置具备相应隔离边界的环境。多进程编译器通常无法在此模式下运行。
- 运行 `cargo test --locked -p clavis-local --lib --test execution readonly -- --include-ignored` 可复测检查结果、资源上限、无效策略被拒绝，以及真实 Rust 进程尝试写文件、创建子进程和网络套接字时的拒绝行为。测试使用当前 `rustc` 编译临时程序。

## 检查失败后的修复

只有操作者确认可安全重复的检查命令才能声明 `check_only: true`。该选项表示宿主对其行为的承诺，具体读写限制由后端决定。命令依然独占工作区并逐次审批。自主任务在收到明确的非零退出码后，会回传错误、清除未派发步骤并消耗一次修正预算。后续写操作使之前通过的检查失效。同名检查必须重新成功，任务才能通过验收。超时、被信号终止和普通写命令失败不会走这条重试路径。

运行 `./bin/clavis-repair` 能在临时目录演示真实的 grep 检查、补丁和再次检查。演示使用固定的本地脚本化模型，执行权限仅由示例程序针对写死的三次请求确认。默认守护进程不开启命令能力。
