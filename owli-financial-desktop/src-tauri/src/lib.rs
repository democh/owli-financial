//! Owli Financial 桌面端 — Tauri 2.0 应用入口
//!
//! 核心职责：
//! 1. 启动 Python 后端（sidecar），监听 127.0.0.1:8000
//! 2. 等待后端就绪后加载前端 webview
//! 3. 应用退出时自动终止后端进程
//! 4. 提供前端可调用的 Tauri Command 获取后端地址

use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use tauri::{Manager, WindowEvent};

#[cfg(unix)]
use std::os::unix::process::CommandExt;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NEW_PROCESS_GROUP: u32 = 0x00000200;

// ── 常量 ──

const BACKEND_HOST: &str = "127.0.0.1";
const BACKEND_PORT: u16 = 8000;
const HEALTH_CHECK_TIMEOUT_SECS: u64 = 30;
const HEALTH_CHECK_INTERVAL_MS: u64 = 500;

// ── 全局状态 ──

/// Sidecar 子进程句柄，应用退出时自动 kill
struct SidecarState {
    child: Mutex<Option<Child>>,
}

// ── Tauri Commands（供前端调用）──

/// 返回后端 REST API 基地址
#[tauri::command]
fn get_backend_url() -> String {
    format!("http://{}:{}", BACKEND_HOST, BACKEND_PORT)
}

/// 返回后端 WebSocket 地址（聊天通道）
#[tauri::command]
fn get_backend_ws_url(channel: Option<String>) -> String {
    let ch = channel.unwrap_or_else(|| "chat".to_string());
    format!("ws://{}:{}/ws/{}", BACKEND_HOST, BACKEND_PORT, ch)
}

/// 检查后端是否在线
#[tauri::command]
fn check_backend_health() -> bool {
    is_port_open(BACKEND_HOST, BACKEND_PORT)
}

// ── Sidecar 管理 ──

/// 检查端口是否可连接
fn is_port_open(host: &str, port: u16) -> bool {
    std::net::TcpStream::connect_timeout(
        &format!("{}:{}", host, port).parse().unwrap(),
        Duration::from_millis(500),
    )
    .is_ok()
}

/// 探测后端服务器目录路径
///
/// 优先级：
/// 1. 环境变量 OWLI_SERVER_DIR（显式指定）
/// 2. CARGO_MANIFEST_DIR/../../owli-financial-server（dev 模式，Cargo 编译时确定）
/// 3. 可执行文件所在目录的相对路径（app bundle 模式）
/// 4. 当前工作目录/../owli-financial-server（fallback）
fn resolve_server_dir() -> String {
    // 1. 环境变量显式指定
    if let Ok(dir) = std::env::var("OWLI_SERVER_DIR") {
        return dir;
    }

    // 2. Dev 模式：通过 CARGO_MANIFEST_DIR 定位
    if let Ok(manifest_dir) = std::env::var("CARGO_MANIFEST_DIR") {
        let candidate = format!("{}/../../owli-financial-server", manifest_dir);
        if std::path::Path::new(&candidate).exists() {
            return candidate;
        }
    }

    // 3. App bundle 模式：通过可执行文件路径定位
    // 可执行文件位于: .../Owli Financial.app/Contents/MacOS/owli-financial-desktop
    // 需要向上 9 级到达 owli-financial/ 目录
    if let Ok(exe_path) = std::env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            eprintln!("[owli-financial] exe_dir: {:?}", exe_dir);
            // macOS app bundle: exe_dir = .../Owli Financial.app/Contents/MacOS
            // 向上 9 级到达 owli-financial/，然后进入 owli-financial-server
            let candidate = exe_dir
                .join("../../../../../../../../../owli-financial-server");
            eprintln!("[owli-financial] candidate: {:?}", candidate);
            if candidate.exists() {
                if let Ok(canonical) = candidate.canonicalize() {
                    eprintln!("[owli-financial] 找到 server 目录: {:?}", canonical);
                    return canonical.to_string_lossy().to_string();
                }
            }
        }
    }

    // 4. Fallback：相对于可执行文件所在目录，向上查找直到找到 owli-financial-server
    if let Ok(exe_path) = std::env::current_exe() {
        let mut current = exe_path.parent();
        // 最多向上查找 15 级目录
        for _ in 0..15 {
            if let Some(dir) = current {
                let candidate = dir.join("owli-financial-server");
                if candidate.exists() {
                    eprintln!("[owli-financial] 找到 server 目录 (fallback): {:?}", candidate);
                    if let Ok(canonical) = candidate.canonicalize() {
                        return canonical.to_string_lossy().to_string();
                    }
                    return candidate.to_string_lossy().to_string();
                }
                current = dir.parent();
            } else {
                break;
            }
        }
    }

    "../owli-financial-server".to_string()
}

/// 查找可执行文件的绝对路径
///
/// 在 macOS app bundle 中运行时，PATH 受限，需要在常见位置搜索
fn find_executable(name: &str) -> Option<String> {
    // 常见路径列表（优先级从高到低）
    let common_paths = [
        format!("/Library/Frameworks/Python.framework/Versions/3.13/bin/{}", name),
        format!("/Library/Frameworks/Python.framework/Versions/3.12/bin/{}", name),
        format!("/Library/Frameworks/Python.framework/Versions/3.11/bin/{}", name),
        format!("/Library/Frameworks/Python.framework/Versions/3.10/bin/{}", name),
        format!("/opt/homebrew/bin/{}", name),
        format!("/usr/local/bin/{}", name),
        format!("/usr/bin/{}", name),
    ];

    // 先检查常见路径
    for path in &common_paths {
        if std::path::Path::new(path).exists() {
            return Some(path.clone());
        }
    }

    // 尝试通过 which/where 查找
    let cmd = if cfg!(target_os = "windows") { "where" } else { "which" };
    if let Ok(output) = Command::new(cmd).arg(name).output() {
        if output.status.success() {
            let path = String::from_utf8_lossy(&output.stdout).trim().to_string();
            if !path.is_empty() {
                return Some(path);
            }
        }
    }

    None
}

/// 查找打包的 sidecar 二进制路径
///
/// 查找顺序：
/// 1. 环境变量 OWLI_SIDEKAR_PATH
/// 2. 与可执行文件同目录的 owli-financial-server-{triple}（Tauri externalBin）
/// 3. 与可执行文件同目录的 owli-financial-server
fn find_bundled_sidecar() -> Option<String> {
    // 1. 环境变量
    if let Ok(path) = std::env::var("OWLI_SIDEKAR_PATH") {
        if std::path::Path::new(&path).exists() {
            return Some(path);
        }
    }

    // 2. 与可执行文件同目录
    if let Ok(exe_path) = std::env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            // Tauri externalBin 命名规则: binary_name-triple
            #[cfg(target_arch = "aarch64")]
            let triple_name = "owli-financial-server-aarch64-apple-darwin";
            #[cfg(target_arch = "x86_64")]
            let triple_name = "owli-financial-server-x86_64-apple-darwin";

            let candidate = exe_dir.join(triple_name);
            if candidate.exists() {
                return Some(candidate.to_string_lossy().to_string());
            }

            // 不带 triple 后缀的名称
            let candidate = exe_dir.join("owli-financial-server");
            if candidate.exists() {
                return Some(candidate.to_string_lossy().to_string());
            }
        }
    }

    None
}

/// 查找 .env 配置文件路径
///
/// 查找顺序：
/// 1. 环境变量 DOTENV_PATH
/// 2. server 目录下的 .env
/// 3. app data 目录下的 .env
fn find_env_file(server_dir: &str, app_data_dir: Option<&std::path::Path>) -> Option<String> {
    // 1. 环境变量
    if let Ok(path) = std::env::var("DOTENV_PATH") {
        if std::path::Path::new(&path).exists() {
            return Some(path);
        }
    }

    // 2. server 目录下
    let server_env = std::path::Path::new(server_dir).join(".env");
    if server_env.exists() {
        return Some(server_env.to_string_lossy().to_string());
    }

    // 3. app data 目录下
    if let Some(data_dir) = app_data_dir {
        let data_env = data_dir.join(".env");
        if data_env.exists() {
            return Some(data_env.to_string_lossy().to_string());
        }
    }

    None
}

/// 启动 Python 后端 sidecar
///
/// 返回 Ok(None) 表示后端已在运行（无需启动也无需关闭）。
/// 返回 Ok(Some(child)) 表示成功启动了新进程。
/// 返回 Err 表示启动失败。
fn start_sidecar(workspace: &str, app_data_dir: Option<&std::path::Path>) -> Result<Option<Child>, String> {
    // 如果端口已开放，说明后端已在运行（可能是用户手动启动或热重载）
    if is_port_open(BACKEND_HOST, BACKEND_PORT) {
        eprintln!(
            "[owli-financial] 检测到后端已在 {}:{} 运行，跳过启动",
            BACKEND_HOST, BACKEND_PORT
        );
        return Ok(None);
    }

    let port_str = BACKEND_PORT.to_string();
    let server_dir = resolve_server_dir();

    // 查找 .env 配置文件
    let env_file = find_env_file(&server_dir, app_data_dir);
    if let Some(ref ef) = env_file {
        eprintln!("[owli-financial] 找到 .env 配置: {}", ef);
    } else {
        eprintln!("[owli-financial] 警告: 未找到 .env 配置文件");
    }

    // 优先使用打包的 sidecar 二进制（生产环境）
    if let Some(binary_path) = find_bundled_sidecar() {
        eprintln!("[owli-financial] 使用打包的 sidecar: {}", binary_path);
        let mut cmd = Command::new(&binary_path);
        cmd.args([
                "--web",
                "--host", BACKEND_HOST,
                "--port", &port_str,
                "--workspace", workspace,
            ]);
        if let Some(ref ef) = env_file {
            cmd.arg("--env-file").arg(ef);
        }
        // 创建新进程组，便于退出时杀死所有子进程
        #[cfg(unix)]
        cmd.process_group(0);
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NEW_PROCESS_GROUP);
        let child = cmd
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .spawn()
            .map_err(|e| format!("启动打包的 sidecar 失败: {}", e))?;
        return Ok(Some(child));
    }

    // Dev 模式：使用 uv run
    eprintln!(
        "[owli-financial] 在 {} 下启动后端 (uv run)...",
        server_dir
    );

    let uv_cmd = find_executable("uv").unwrap_or_else(|| "uv".to_string());
    eprintln!("[owli-financial] 使用 uv: {}", uv_cmd);

    let mut cmd = Command::new(&uv_cmd);
    cmd.args([
            "run",
            "owli-financial-server",
            "--web",
            "--host", BACKEND_HOST,
            "--port", &port_str,
            "--workspace", workspace,
        ])
        .current_dir(&server_dir)
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    // 创建新进程组，便于退出时杀死所有子进程
    #[cfg(unix)]
    cmd.process_group(0);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NEW_PROCESS_GROUP);
    let child = cmd.spawn();

    match child {
        Ok(c) => {
            eprintln!("[owli-financial] 后端已启动 (uv run)");
            return Ok(Some(c));
        }
        Err(e) => {
            eprintln!(
                "[owli-financial] uv 启动失败: {}, 尝试 python -m ...",
                e
            );
        }
    }

    // Fallback：直接用 python3 -m
    let python_cmd = find_executable("python3")
        .or_else(|| find_executable("python"))
        .unwrap_or_else(|| "python3".to_string());
    eprintln!("[owli-financial] 使用 python: {}", python_cmd);

    let mut cmd = Command::new(&python_cmd);
    cmd.args([
            "-m",
            "owli_financial_server",
            "--web",
            "--host", BACKEND_HOST,
            "--port", &port_str,
            "--workspace", workspace,
        ])
        .current_dir(&server_dir)
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    // 创建新进程组，便于退出时杀死所有子进程
    #[cfg(unix)]
    cmd.process_group(0);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NEW_PROCESS_GROUP);
    let child = cmd.spawn()
        .map_err(|e| format!("启动后端失败 (uv & python 均不可用): {}", e))?;

    eprintln!("[owli-financial] 后端已启动 (python -m)");
    Ok(Some(child))
}

/// 轮询等待后端就绪
fn wait_for_backend() -> Result<(), String> {
    let start = Instant::now();
    let timeout = Duration::from_secs(HEALTH_CHECK_TIMEOUT_SECS);

    while start.elapsed() < timeout {
        if is_port_open(BACKEND_HOST, BACKEND_PORT) {
            // 额外等待，确保 HTTP 服务完全就绪
            std::thread::sleep(Duration::from_millis(300));
            eprintln!("[owli-financial] 后端已就绪 ✅");
            return Ok(());
        }
        std::thread::sleep(Duration::from_millis(HEALTH_CHECK_INTERVAL_MS));
    }

    Err(format!(
        "后端在 {} 秒内未就绪，请检查后端日志",
        HEALTH_CHECK_TIMEOUT_SECS
    ))
}

/// 终止 sidecar 进程及其所有子进程（Unix: macOS/Linux）
#[cfg(unix)]
fn kill_sidecar(mut child: Child) {
    use libc::{killpg, SIGTERM};
    let pid = child.id() as i32;
    // 杀死整个进程组
    unsafe {
        let _ = killpg(pid, SIGTERM);
    }
    let _ = child.wait();
}

/// 终止 sidecar 进程及其所有子进程（Windows）
#[cfg(windows)]
fn kill_sidecar(mut child: Child) {
    use std::process::Command;
    let pid = child.id();
    // 使用 taskkill /T 杀死进程树
    let _ = Command::new("taskkill")
        .args(["/F", "/T", "/PID", &pid.to_string()])
        .output();
    let _ = child.wait();
}

// ── 应用入口 ──

pub fn run() {
    let sidecar = SidecarState {
        child: Mutex::new(None),
    };

    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .manage(sidecar)
        .invoke_handler(tauri::generate_handler![
            get_backend_url,
            get_backend_ws_url,
            check_backend_health
        ])
        .setup(|app| {
            // 获取 app data 目录（生产模式用于存放 workspace 和 .env）
            let app_data_dir = app.path().app_data_dir().ok();

            // 确定工作空间路径
            let workspace = if is_dev_mode() {
                // Dev 模式：使用项目根目录下的 workspace/
                let server_dir = resolve_server_dir();
                let ws = std::path::Path::new(&server_dir)
                    .parent()
                    .unwrap_or(std::path::Path::new("."))
                    .join("workspace");
                ws.to_string_lossy().to_string()
            } else {
                // 生产模式：使用应用数据目录下的 workspace/
                let data_dir = app
                    .path()
                    .app_data_dir()
                    .map_err(|e| format!("获取数据目录失败: {}", e))?;
                std::fs::create_dir_all(&data_dir)
                    .map_err(|e| format!("创建数据目录失败: {}", e))?;
                let ws = data_dir.join("workspace");
                std::fs::create_dir_all(&ws)
                    .map_err(|e| format!("创建工作空间失败: {}", e))?;
                ws.to_string_lossy().to_string()
            };

            eprintln!(
                "[owli-financial] 工作空间: {}",
                workspace
            );

            // 启动后端
            match start_sidecar(&workspace, app_data_dir.as_deref()) {
                Ok(Some(child)) => {
                    app.state::<SidecarState>()
                        .child
                        .lock()
                        .unwrap()
                        .replace(child);
                }
                Ok(None) => {
                    // 后端已在运行，无需启动
                }
                Err(e) => {
                    eprintln!("[owli-financial] ❌ 启动后端失败: {}", e);
                    eprintln!(
                        "[owli-financial] 前端可能无法连接到后端，请手动启动后端"
                    );
                }
            }

            // 等待后端就绪（不阻塞窗口创建，但给一定等待时间）
            match wait_for_backend() {
                Ok(()) => {}
                Err(e) => {
                    eprintln!("[owli-financial] ⚠️ {}", e);
                }
            }

            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { .. } = event {
                // 终止后端进程（包括所有子进程）
                let state: tauri::State<SidecarState> = window.app_handle().state();
                let child_opt = state.child.lock().unwrap().take();
                if let Some(child) = child_opt {
                    eprintln!("[owli-financial] 正在停止后端进程...");
                    kill_sidecar(child);
                    eprintln!("[owli-financial] 后端进程已停止 ✅");
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

/// 判断是否为开发模式
fn is_dev_mode() -> bool {
    // 在 dev 模式下 CARGO_MANIFEST_DIR 环境变量存在
    // 且对应的 owli-financial-server 目录存在
    if let Ok(manifest_dir) = std::env::var("CARGO_MANIFEST_DIR") {
        let candidate = format!("{}/../../owli-financial-server", manifest_dir);
        return std::path::Path::new(&candidate).exists();
    }
    false
}
