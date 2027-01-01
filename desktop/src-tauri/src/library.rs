//! Desktop library selection: config file, validation, picker flow, and pages.
//!
//! This module never touches the library until a selection has passed the Rust
//! checks. The backend repeats validation independently before importing
//! `app.db`, so a Rust bug cannot cause an empty library to be created.

use std::collections::HashSet;
use std::env;
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde_json::json;
use tauri::menu::{CheckMenuItem, MenuEvent, PredefinedMenuItem};
use tauri::{AppHandle, Manager, Url};
use tauri_plugin_dialog::DialogExt;

use crate::backend::{self, BackendState, StartFailure};
use crate::ui_store;

pub const CHANGE_LIBRARY_MENU_ID: &str = "change-library";
/// App menu › 打开最近的图库; local items are `open-recent-menu/<n>` (an index
/// into the shell's own recent list), cloud items are `open-cloud-menu/<id>`.
pub const RECENT_MENU_ID: &str = "open-recent-menu";
pub const CLOUD_MENU_ID: &str = "open-cloud-menu";
pub const ACTION_SCHEME: &str = "imagen-action";
pub const CHANGE_LIBRARY_ACTION: &str = "change-library";
pub const REVEAL_LIBRARY_ACTION: &str = "reveal-library";
/// Settings › Library: native folder dialog first; the current backend keeps
/// running until a folder is actually picked.
pub const OPEN_LIBRARY_ACTION: &str = "open-library";
pub const CREATE_LIBRARY_ACTION: &str = "create-library";
/// `imagen-action://open-recent/<n>` — an index into the shell's own recent
/// list, never a path.
pub const OPEN_RECENT_ACTION: &str = "open-recent";
/// `imagen-action://open-path?p=<path>` — Settings' typed path. The one action
/// that carries a path: the shell validates it and asks the user to confirm in
/// a native dialog before anything changes.
pub const OPEN_PATH_ACTION: &str = "open-path";
/// `imagen-action://open-cloud/<uuid>` — switch to a cloud library registered
/// in `cloud.json`. Never carries a URL or token.
pub const OPEN_CLOUD_ACTION: &str = "open-cloud";
/// `imagen-action://connect-cloud` — open `/connect` (directly on a running
/// backend, or via an unconnected gateway from Startup).
pub const CONNECT_CLOUD_ACTION: &str = "connect-cloud";
/// `imagen-action://cancel-connect` — leave the unconnected gateway and return
/// to the startup page.
pub const CANCEL_CONNECT_ACTION: &str = "cancel-connect";
/// `imagen-action://open-cloud-web` — open the current cloud library's public
/// address (from `cloud.json`) in the system browser.
pub const OPEN_CLOUD_WEB_ACTION: &str = "open-cloud-web";
pub const CONNECT_PATH: &str = "/connect";
const RECENT_KEY: &str = "recent_libraries";
const MAX_RECENT: usize = 8;
pub const CONFIG_VERSION: u64 = 1;
const SQLITE_HEADER: &[u8] = b"SQLite format 3\0";

#[derive(Clone)]
struct RemoteSwitchNotice {
    target_path: PathBuf,
    previous_path: PathBuf,
    by: String,
    name: String,
    at: Instant,
}

fn remote_switch_notice() -> &'static Mutex<Option<RemoteSwitchNotice>> {
    static NOTICE: OnceLock<Mutex<Option<RemoteSwitchNotice>>> = OnceLock::new();
    NOTICE.get_or_init(|| Mutex::new(None))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LibraryMode {
    Existing,
    Create,
    Auto,
}

impl LibraryMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Existing => "existing",
            Self::Create => "create",
            Self::Auto => "auto",
        }
    }

    fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "existing" => Some(Self::Existing),
            "create" => Some(Self::Create),
            "auto" => Some(Self::Auto),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum LibrarySelection {
    Local { path: PathBuf, mode: LibraryMode },
    Cloud(String),
    ConnectCloud,
}

impl LibrarySelection {
    pub fn local_path(&self) -> Option<&Path> {
        match self {
            Self::Local { path, .. } => Some(path),
            Self::Cloud(_) | Self::ConnectCloud => None,
        }
    }

    pub fn cloud_id(&self) -> Option<&str> {
        match self {
            Self::Cloud(id) => Some(id),
            Self::Local { .. } | Self::ConnectCloud => None,
        }
    }

    pub fn is_cloud(&self) -> bool {
        matches!(self, Self::Cloud(_) | Self::ConnectCloud)
    }

    pub fn is_active_library(&self) -> bool {
        matches!(self, Self::Local { .. } | Self::Cloud(_))
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DesktopConfigData {
    pub library: Option<PathBuf>,
    pub cloud: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CloudLibraryEntry {
    pub id: String,
    pub name: String,
    pub url: String,
    pub opened_at: u64,
}

#[derive(Clone, Debug)]
pub struct LibraryProblem {
    pub path: PathBuf,
    pub reason: String,
}

pub struct Startup {
    pub test_mode: bool,
    pub config_path: Option<PathBuf>,
    pub library: Option<LibrarySelection>,
    pub problem: Option<LibraryProblem>,
    pub notice: Option<String>,
    pub log_dir: PathBuf,
}

#[cfg(debug_assertions)]
fn nonempty_env(name: &str) -> Option<String> {
    env::var(name)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

fn absolute(path: PathBuf) -> Result<PathBuf, String> {
    if path.is_absolute() {
        Ok(path)
    } else {
        env::current_dir()
            .map(|cwd| cwd.join(path))
            .map_err(|e| format!("无法解析绝对路径：{e}"))
    }
}

fn default_config_path(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .home_dir()
        .map(|home| home.join(".config/imagen/desktop.json"))
        .map_err(|e| format!("无法解析配置目录：{e}"))
}

pub fn is_valid_library_id(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 64
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

pub fn is_valid_uuid(raw: &str) -> bool {
    let bytes = raw.as_bytes();
    if bytes.len() != 36 {
        return false;
    }
    bytes.iter().enumerate().all(|(i, &b)| match i {
        8 | 13 | 18 | 23 => b == b'-',
        _ => b.is_ascii_hexdigit(),
    })
}

fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let y = year - if month <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let doy = (153 * (month + if month > 2 { -3 } else { 9 }) + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn parse_opened_at(val: Option<&serde_json::Value>) -> u64 {
    let Some(val) = val else {
        return 0;
    };
    if let Some(secs) = val.as_u64() {
        return secs;
    }
    let Some(raw) = val.as_str() else {
        return 0;
    };
    let s = raw.trim();
    if s.len() < 19 {
        return 0;
    }
    let bytes = s.as_bytes();
    if bytes[4] != b'-' || bytes[7] != b'-' || (bytes[10] != b'T' && bytes[10] != b' ') || bytes[13] != b':' || bytes[16] != b':' {
        return 0;
    }
    let Ok(year) = s[0..4].parse::<i64>() else { return 0 };
    let Ok(month) = s[5..7].parse::<i64>() else { return 0 };
    let Ok(day) = s[8..10].parse::<i64>() else { return 0 };
    let Ok(hour) = s[11..13].parse::<i64>() else { return 0 };
    let Ok(min) = s[14..16].parse::<i64>() else { return 0 };
    let Ok(sec) = s[17..19].parse::<i64>() else { return 0 };
    if !(1..=12).contains(&month)
        || !(1..=31).contains(&day)
        || !(0..=23).contains(&hour)
        || !(0..=59).contains(&min)
        || !(0..=60).contains(&sec)
    {
        return 0;
    }
    let mut ts = days_from_civil(year, month, day) * 86400 + hour * 3600 + min * 60 + sec;
    // Handle optional fractional seconds followed by Z or ±HH:MM offset.
    let mut tail = &s[19..];
    if let Some(rest) = tail.strip_prefix('.') {
        let frac_len = rest.bytes().take_while(|b| b.is_ascii_digit()).count();
        tail = &rest[frac_len..];
    }
    if let Some(offset_part) = tail.strip_prefix('+').or_else(|| tail.strip_prefix('-')) {
        let sign = if tail.starts_with('+') { 1i64 } else { -1i64 };
        if offset_part.len() >= 5 && offset_part.as_bytes()[2] == b':' {
            if let (Ok(oh), Ok(om)) = (
                offset_part[0..2].parse::<i64>(),
                offset_part[3..5].parse::<i64>(),
            ) {
                ts -= sign * (oh * 3600 + om * 60);
            }
        }
    }
    u64::try_from(ts).unwrap_or(0)
}

/// Read `cloud.json` (read-only from Rust per D5). Missing, empty, or corrupt
/// files cleanly return an empty list.
pub fn read_cloud_libraries_from_path(path: &Path) -> Vec<CloudLibraryEntry> {
    let data = match fs::read(path) {
        Ok(data) if !data.is_empty() => data,
        _ => return Vec::new(),
    };
    let Ok(value) = serde_json::from_slice::<serde_json::Value>(&data) else {
        return Vec::new();
    };
    let Some(obj) = value.as_object() else {
        return Vec::new();
    };
    if let Some(ver) = obj.get("version").and_then(serde_json::Value::as_u64) {
        if ver != CONFIG_VERSION {
            return Vec::new();
        }
    }
    let Some(items) = obj.get("libraries").and_then(serde_json::Value::as_array) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in items {
        let Some(entry) = item.as_object() else {
            continue;
        };
        let Some(id) = entry
            .get("id")
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .filter(|id| is_valid_library_id(id))
        else {
            continue;
        };
        let Some(url) = entry
            .get("url")
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .map(|u| u.trim_end_matches('/'))
            .filter(|u| !u.is_empty())
        else {
            continue;
        };
        if !seen.insert(id.to_string()) {
            continue;
        }
        let name = entry
            .get("name")
            .and_then(serde_json::Value::as_str)
            .map(str::trim)
            .filter(|n| !n.is_empty())
            .unwrap_or(id)
            .to_string();
        let opened_at = parse_opened_at(entry.get("opened_at"));
        out.push(CloudLibraryEntry {
            id: id.to_string(),
            name,
            url: url.to_string(),
            opened_at,
        });
    }
    out
}

pub fn cloud_libraries(app: &AppHandle) -> Vec<CloudLibraryEntry> {
    let Some(path) = ui_store::cloud_path(app) else {
        return Vec::new();
    };
    read_cloud_libraries_from_path(&path)
}

pub fn find_cloud_library(app: &AppHandle, id: &str) -> Option<CloudLibraryEntry> {
    cloud_libraries(app).into_iter().find(|item| item.id == id)
}

pub fn current_selection(app: &AppHandle) -> Option<LibrarySelection> {
    let state = app.state::<BackendState>();
    let config = state.config.read().unwrap_or_else(|p| p.into_inner());
    config.library.clone()
}

/// The manifest entry of the open cloud library. A library that vanished from
/// `cloud.json` while open is still a cloud library, named by its id.
pub fn current_cloud(app: &AppHandle) -> Option<CloudLibraryEntry> {
    let selection = current_selection(app)?;
    let id = selection.cloud_id()?;
    Some(find_cloud_library(app, id).unwrap_or_else(|| CloudLibraryEntry {
        id: id.to_string(),
        name: id.to_string(),
        url: String::new(),
        opened_at: 0,
    }))
}

pub fn is_cloud_library(app: &AppHandle) -> bool {
    matches!(current_selection(app), Some(LibrarySelection::Cloud(_)))
}

/// `https://imagen.example.com` -> `imagen.example.com`, for display.
pub fn url_host(url: &str) -> &str {
    let rest = url.split_once("://").map_or(url, |(_, rest)| rest);
    rest.split('/').next().unwrap_or(rest)
}

pub fn read_config(path: &Path) -> Result<Option<DesktopConfigData>, String> {
    let data = match fs::read(path) {
        Ok(data) => data,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(format!("无法读取配置文件 {}：{err}", path.display())),
    };
    let value: serde_json::Value = serde_json::from_slice(&data)
        .map_err(|e| format!("配置文件不是有效 JSON：{e}"))?;
    let version = value
        .get("version")
        .and_then(serde_json::Value::as_u64)
        .ok_or_else(|| "配置缺少 version".to_string())?;
    if version != CONFIG_VERSION {
        return Err(format!(
            "配置版本不支持：{version}（期望 {CONFIG_VERSION}）"
        ));
    }

    let library = match value.get("library") {
        None | Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::String(raw)) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                None
            } else {
                let p = PathBuf::from(trimmed);
                if !p.is_absolute() {
                    return Err("配置里的 library 必须是绝对路径".to_string());
                }
                Some(p)
            }
        }
        Some(_) => return Err("配置里的 library 必须是字符串".to_string()),
    };

    let cloud = match value.get("cloud") {
        None | Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::String(raw)) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                None
            } else if is_valid_library_id(trimmed) {
                Some(trimmed.to_string())
            } else {
                return Err("配置里的 cloud 格式无效".to_string());
            }
        }
        Some(_) => return Err("配置里的 cloud 必须是字符串".to_string()),
    };

    if library.is_none() && cloud.is_none() {
        return Err("配置缺少 library".to_string());
    }

    Ok(Some(DesktopConfigData { library, cloud }))
}

fn atomic_write_json_value(path: &Path, value: &serde_json::Value) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| "配置文件没有父目录".to_string())?;
    fs::create_dir_all(parent)
        .map_err(|e| format!("无法创建配置目录 {}：{e}", parent.display()))?;
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = parent.join(format!(
        ".{}.tmp.{}.{}",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("desktop.json"),
        std::process::id(),
        stamp
    ));
    let bytes =
        serde_json::to_vec_pretty(value).map_err(|e| format!("无法序列化配置：{e}"))?;
    let result = (|| -> Result<(), String> {
        let mut file = File::create(&tmp)
            .map_err(|e| format!("无法创建临时配置 {}：{e}", tmp.display()))?;
        file.write_all(&bytes)
            .map_err(|e| format!("无法写入临时配置：{e}"))?;
        file.sync_all()
            .map_err(|e| format!("无法同步临时配置：{e}"))?;
        drop(file);
        fs::rename(&tmp, path)
            .map_err(|e| format!("无法替换配置文件 {}：{e}", path.display()))
    })();
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result
}

/// Atomically replace the config file for a local library selection.
pub fn write_config(path: &Path, library: &Path) -> Result<(), String> {
    if !library.is_absolute() {
        return Err("图库路径必须是绝对路径".to_string());
    }
    atomic_write_json_value(
        path,
        &json!({
            "version": CONFIG_VERSION,
            "library": library.to_string_lossy(),
        }),
    )
}

/// Atomically replace the config file for a cloud library selection while
/// preserving any existing local `library` path so downgrading still opens it.
pub fn write_cloud_config(path: &Path, cloud_id: &str) -> Result<(), String> {
    if !is_valid_library_id(cloud_id) {
        return Err("无效的云端图库 ID".to_string());
    }
    let preserved_library = read_config(path).ok().flatten().and_then(|cfg| cfg.library);
    let value = match preserved_library {
        Some(lib) => json!({
            "version": CONFIG_VERSION,
            "library": lib.to_string_lossy(),
            "cloud": cloud_id,
        }),
        None => json!({
            "version": CONFIG_VERSION,
            "cloud": cloud_id,
        }),
    };
    atomic_write_json_value(path, &value)
}

pub fn write_config_for_selection(
    path: &Path,
    selection: &LibrarySelection,
) -> Result<(), String> {
    match selection {
        LibrarySelection::Local { path: lib, .. } => write_config(path, lib),
        LibrarySelection::Cloud(id) => write_cloud_config(path, id),
        LibrarySelection::ConnectCloud => Ok(()),
    }
}

fn sqlite_header_ok(path: &Path) -> Result<(), String> {
    let mut file =
        File::open(path).map_err(|e| format!("无法读取 app.db {}：{e}", path.display()))?;
    let mut header = [0u8; 16];
    file.read_exact(&mut header)
        .map_err(|_| "app.db 小于 16 字节".to_string())?;
    if header != SQLITE_HEADER {
        return Err("app.db 的文件头不是 SQLite format 3".to_string());
    }
    Ok(())
}

pub fn validate_existing(path: &Path) -> Result<(), String> {
    let resolved = fs::canonicalize(path)
        .map_err(|_| format!("图库不可用：目录不存在：{}", path.display()))?;
    let metadata = fs::metadata(&resolved)
        .map_err(|e| format!("图库不可用：{}：{e}", resolved.display()))?;
    if !metadata.is_dir() {
        return Err(format!("图库不可用：不是目录：{}", path.display()));
    }
    let db = resolved.join("app.db");
    let db_meta =
        fs::metadata(&db).map_err(|_| format!("图库不可用：缺少 app.db：{db:?}"))?;
    if !db_meta.is_file() {
        return Err(format!("图库不可用：app.db 不是普通文件：{db:?}"));
    }
    sqlite_header_ok(&db)
}

pub fn validate_create(path: &Path) -> Result<(), String> {
    if !path.is_absolute() {
        return Err("新建图库路径必须是绝对路径".to_string());
    }
    if path.is_symlink() {
        return Err("新建图库不能使用软链接".to_string());
    }
    if path.exists() {
        if !path.is_dir() {
            return Err(format!("新建图库路径不是目录：{}", path.display()));
        }
        let mut entries = fs::read_dir(path)
            .map_err(|e| format!("无法读取目录 {}：{e}", path.display()))?;
        if entries.any(|entry| {
            entry
                .ok()
                .map(|e| e.file_name() != ".DS_Store" && e.file_name() != ".synthetic")
                .unwrap_or(true)
        }) {
            return Err("新建图库要求空目录（忽略 .DS_Store / .synthetic 测试标记）".to_string());
        }
    } else {
        let parent = path
            .parent()
            .ok_or_else(|| "新建图库路径没有父目录".to_string())?;
        if !parent.is_dir() {
            return Err(format!("新建图库的父目录不存在：{}", parent.display()));
        }
    }
    Ok(())
}

pub fn resolve_startup(
    app: &AppHandle,
    env_data: Option<String>,
    env_config: Option<String>,
    env_log: Option<String>,
) -> Result<Startup, String> {
    let test_mode = env_data.is_some() || env_config.is_some();

    if let Some(data_dir) = env_data {
        let path = absolute(PathBuf::from(data_dir))?;
        let log_dir = match env_log {
            Some(dir) => absolute(PathBuf::from(dir))?,
            None => path.join("logs"),
        };
        return Ok(Startup {
            test_mode,
            config_path: None,
            library: Some(LibrarySelection::Local {
                path,
                mode: LibraryMode::Auto,
            }),
            problem: None,
            notice: None,
            log_dir,
        });
    }

    let config_path = match env_config {
        Some(raw) => absolute(PathBuf::from(raw))?,
        None => default_config_path(app)?,
    };
    let log_dir = match env_log {
        Some(dir) => absolute(PathBuf::from(dir))?,
        None => config_path
            .parent()
            .map(|parent| parent.join("logs"))
            .ok_or_else(|| "配置文件没有父目录".to_string())?,
    };

    match read_config(&config_path) {
        Ok(None) => Ok(Startup {
            test_mode,
            config_path: Some(config_path),
            library: None,
            problem: None,
            notice: None,
            log_dir,
        }),
        Ok(Some(cfg)) => {
            if let Some(cloud_id) = cfg.cloud {
                let cloud_path = config_path
                    .parent()
                    .map(|parent| parent.join(ui_store::CLOUD_FILE));
                let exists = cloud_path
                    .as_deref()
                    .map(|p| {
                        read_cloud_libraries_from_path(p)
                            .iter()
                            .any(|entry| entry.id == cloud_id)
                    })
                    .unwrap_or(false);
                if exists {
                    Ok(Startup {
                        test_mode,
                        config_path: Some(config_path),
                        library: Some(LibrarySelection::Cloud(cloud_id)),
                        problem: None,
                        notice: None,
                        log_dir,
                    })
                } else {
                    Ok(Startup {
                        test_mode,
                        config_path: Some(config_path),
                        library: None,
                        problem: None,
                        notice: Some(format!(
                            "上次打开的云端图库已不在清单中（{cloud_id}），请重新选择或连接。"
                        )),
                        log_dir,
                    })
                }
            } else if let Some(library) = cfg.library {
                match validate_existing(&library) {
                    Ok(()) => Ok(Startup {
                        test_mode,
                        config_path: Some(config_path),
                        library: Some(LibrarySelection::Local {
                            path: library,
                            mode: LibraryMode::Existing,
                        }),
                        problem: None,
                        notice: None,
                        log_dir,
                    }),
                    Err(reason) => Ok(Startup {
                        test_mode,
                        config_path: Some(config_path),
                        library: None,
                        problem: Some(LibraryProblem {
                            path: library,
                            reason,
                        }),
                        notice: None,
                        log_dir,
                    }),
                }
            } else {
                Ok(Startup {
                    test_mode,
                    config_path: Some(config_path),
                    library: None,
                    problem: None,
                    notice: Some("配置缺少图库信息。".to_string()),
                    log_dir,
                })
            }
        }
        Err(notice) => Ok(Startup {
            test_mode,
            config_path: Some(config_path),
            library: None,
            problem: None,
            notice: Some(notice),
            log_dir,
        }),
    }
}

fn query_pair(key: &str, value: &str) -> String {
    format!("{key}={}", backend::percent_encode(value))
}

fn library_url(query: &str) -> String {
    if query.is_empty() {
        "tauri://localhost/library.html".to_string()
    } else {
        format!("tauri://localhost/library.html?{query}")
    }
}

fn navigate(app: &AppHandle, url: String) -> bool {
    let Some(window) = app.get_webview_window("main") else {
        return false;
    };
    match url.parse::<Url>() {
        Ok(url) => {
            if let Err(err) = window.navigate(url) {
                backend::log_line(app, &format!("navigate failed: {err}"));
                false
            } else {
                true
            }
        }
        Err(err) => {
            backend::log_line(app, &format!("invalid local url {url}: {err}"));
            false
        }
    }
}

fn finish_library_change(app: &AppHandle) {
    let state = app.state::<BackendState>();
    if state
        .library_change_pending
        .swap(false, std::sync::atomic::Ordering::SeqCst)
    {
        backend::log_line(app, "library change finished");
    }
}

/// The one entry point used by both the menu and the `imagen-action://` page
/// hook. It is deliberately off the UI thread because the flow can stop and
/// restart the backend.
pub fn request_change_library(app: &AppHandle) {
    let handle = app.clone();
    thread::spawn(move || {
        let state = handle.state::<BackendState>();
        if state
            .library_change_pending
            .swap(true, std::sync::atomic::Ordering::SeqCst)
        {
            backend::log_line(&handle, "library change ignored: already in progress");
            return;
        }
        let current = current_selection(&handle);
        // While not yet connected there is nothing to keep running: this is
        // the same as cancelling the connection.
        if current == Some(LibrarySelection::ConnectCloud) {
            leave_connect(&handle);
            return;
        }
        let mut query = match &current {
            Some(selection) => format!("change=1&{}", selection_query(&handle, selection)),
            None => String::new(),
        };
        // In a debug build with an injected pick path, auto-select it so the
        // same flow can be exercised without a human at the dialogs.
        if debug_pick_path().is_some() {
            if !query.is_empty() {
                query.push('&');
            }
            query.push_str("auto=existing");
        }
        if !navigate(&handle, library_url(&query)) {
            finish_library_change(&handle);
        }
    });
}

pub fn show_problem(app: &AppHandle, path: &Path, reason: &str) {
    backend::log_line(
        app,
        &format!("library unavailable: {} ({reason})", path.display()),
    );
    let query = format!(
        "error=1&{}&{}",
        query_pair("path", &path.to_string_lossy()),
        query_pair("reason", reason)
    );
    navigate(app, library_url(&query));
}

/// A cloud gateway that would not start: same page as a broken folder, so the
/// user can retry or pick another library.
pub fn show_cloud_problem(app: &AppHandle, id: &str, reason: &str) {
    backend::log_line(app, &format!("cloud library unavailable: {id} ({reason})"));
    let label = find_cloud_library(app, id)
        .map(|entry| entry.name)
        .unwrap_or_else(|| id.to_string());
    let query = format!(
        "error=1&cloud=1&{}&{}",
        query_pair("path", &label),
        query_pair("reason", reason)
    );
    navigate(app, library_url(&query));
}

pub fn show_notice(app: &AppHandle, notice: &str) {
    backend::log_line(app, &format!("library config notice: {notice}"));
    navigate(app, library_url(&query_pair("notice", notice)));
}

fn eval(app: &AppHandle, script: &str) {
    if let Some(window) = app.get_webview_window("main") {
        if let Err(err) = window.eval(script) {
            backend::log_line(app, &format!("library page eval failed: {err}"));
        }
    }
}

fn eval_notice(app: &AppHandle, message: &str, kind: &str) {
    backend::log_line(app, &format!("library page notice: {message}"));
    let message = serde_json::to_string(message).unwrap_or_else(|_| "\"\"".to_string());
    let kind = serde_json::to_string(kind).unwrap_or_else(|_| "\"info\"".to_string());
    eval(
        app,
        &format!("window.imagenLibraryNotice && window.imagenLibraryNotice({message}, {kind});"),
    );
}

/// Fire the host-window toast once the newly selected library's app page has
/// finished loading. A failed switch leaves the old library configured, so the
/// notice is discarded rather than shown against the wrong library.
pub fn on_page_load(app: &AppHandle, url: &Url) {
    if url.scheme() != "http" || url.host_str() != Some("127.0.0.1") {
        return;
    }
    let current = current_library(app);
    let notice = remote_switch_notice()
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .take();
    let Some(notice) = notice else {
        return;
    };
    if notice.at.elapsed().as_secs() > 120 {
        backend::log_line(app, "remote library switch toast discarded: stale");
        return;
    }
    if current.as_deref() != Some(notice.target_path.as_path()) {
        backend::log_line(app, "remote library switch toast discarded: library did not change");
        return;
    }
    let recents = recent_libraries(app);
    let back = recents
        .iter()
        .position(|(path, _)| path == &notice.previous_path)
        .map(|index| index as i64)
        .unwrap_or(-1);
    let payload = json!({
        "by": notice.by,
        "name": notice.name,
        "back": if back >= 0 { Some(back) } else { None },
    });
    let payload = serde_json::to_string(&payload).unwrap_or_else(|_| "null".to_string());
    eval(
        app,
        &format!(
            "window.setTimeout(function(){{window.dispatchEvent(new CustomEvent('imagen:library-switched',{{detail:{payload}}}));}},500);"
        ),
    );
    backend::log_line(app, "remote library switch toast dispatched");
}

pub fn show_native_error(app: &AppHandle, message: &str) {
    app.dialog()
        .message(message)
        .title("Imagen")
        .kind(tauri_plugin_dialog::MessageDialogKind::Error)
        .show(|_| {});
}

fn restore_config(path: &Path, previous: Option<&[u8]>) -> Result<(), String> {
    match previous {
        Some(bytes) => {
            let parent = path.parent().ok_or("配置文件没有父目录")?;
            let tmp = parent.join(format!(
                ".{}.restore.{}",
                path.file_name().and_then(|s| s.to_str()).unwrap_or("desktop.json"),
                std::process::id()
            ));
            fs::write(&tmp, bytes).map_err(|e| format!("无法恢复配置临时文件：{e}"))?;
            fs::rename(&tmp, path).map_err(|e| format!("无法恢复配置文件：{e}"))
        }
        None => match fs::remove_file(path) {
            Ok(()) => Ok(()),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(err) => Err(format!("无法移除新配置：{err}")),
        },
    }
}

fn candidate_valid(path: &Path, mode: LibraryMode) -> Result<(), String> {
    match mode {
        LibraryMode::Existing => validate_existing(path),
        LibraryMode::Create => validate_create(path),
        LibraryMode::Auto => {
            if path.join("app.db").exists() {
                validate_existing(path)
            } else {
                validate_create(path)
            }
        }
    }
}

/// `path=…` (plus `cloud=1`) describing a library on the startup page.
fn selection_query(app: &AppHandle, selection: &LibrarySelection) -> String {
    match selection {
        LibrarySelection::Local { path, .. } => query_pair("path", &path.to_string_lossy()),
        LibrarySelection::Cloud(id) => {
            let label = find_cloud_library(app, id)
                .map(|entry| entry.name)
                .unwrap_or_else(|| id.clone());
            format!("cloud=1&{}", query_pair("path", &label))
        }
        LibrarySelection::ConnectCloud => "cloud=1".to_string(),
    }
}

fn target_valid(app: &AppHandle, target: &LibrarySelection) -> Result<(), String> {
    match target {
        LibrarySelection::Local { path, mode } => candidate_valid(path, *mode),
        LibrarySelection::Cloud(id) => find_cloud_library(app, id)
            .map(|_| ())
            .ok_or_else(|| "云端图库不在清单里。".to_string()),
        LibrarySelection::ConnectCloud => Ok(()),
    }
}

/// Whether a new backend that never became healthy should be replaced by the
/// one that was running. Local to local keeps its problem page; any switch
/// that involves the cloud goes back.
fn revert_on_failed_start(
    old: Option<&LibrarySelection>,
    target: &LibrarySelection,
    was_healthy: bool,
) -> bool {
    was_healthy && old.is_some_and(|old| old.is_cloud() || target.is_cloud())
}

/// Stop the current backend, validate the candidate, then write config and
/// start the new backend. On validation failure the old library is restarted
/// and its config is left untouched.
pub fn apply_selection(app: &AppHandle, path: PathBuf, mode: LibraryMode) -> Result<(), String> {
    apply_target(app, LibrarySelection::Local { path, mode })
}

pub fn apply_target(app: &AppHandle, target: LibrarySelection) -> Result<(), String> {
    let result = apply_target_inner(app, target);
    finish_library_change(app);
    // The menu's check marks follow whatever ended up open.
    refresh_recent_menu(app);
    result
}

fn apply_target_inner(app: &AppHandle, target: LibrarySelection) -> Result<(), String> {
    let (old_library, config_path, was_healthy) = {
        let state = app.state::<BackendState>();
        let config = state
            .config
            .read()
            .unwrap_or_else(|p| p.into_inner());
        (
            config.library.clone(),
            config.config_path.clone(),
            state.healthy.load(std::sync::atomic::Ordering::SeqCst),
        )
    };
    let old_config_bytes = config_path
        .as_ref()
        .and_then(|p| fs::read(p).ok());

    backend::stop_for_library_change(app);

    if let Err(reason) = target_valid(app, &target) {
        backend::log_line(app, &format!("library change rejected: {reason}"));
        if was_healthy {
            backend::restart_current_async(app);
            show_native_error(app, &format!("未更改图库：{reason}\n已继续使用原来的图库。"));
        } else {
            eval_notice(app, &reason, "error");
        }
        return Err(reason);
    }

    if let Some(config_file) = &config_path {
        if let Err(err) = write_config_for_selection(config_file, &target) {
            if was_healthy {
                backend::restart_current_async(app);
                show_native_error(app, &format!("未更改图库：{err}"));
            } else {
                eval_notice(app, &err, "error");
            }
            return Err(err);
        }
    }

    set_selection(app, Some(target.clone()));

    let restore_old = || {
        if let Some(config_file) = &config_path {
            // Nothing was written for a not-yet-connected gateway.
            if target != LibrarySelection::ConnectCloud {
                if let Err(err) = restore_config(config_file, old_config_bytes.as_deref()) {
                    backend::log_line(app, &format!("failed to restore old config: {err}"));
                }
            }
        }
        set_selection(app, old_library.clone());
    };

    let error = match backend::spawn(app) {
        Ok(_) => match backend::await_healthy(app) {
            Ok(()) | Err(StartFailure::Superseded) => return Ok(()),
            Err(failure) => {
                if !revert_on_failed_start(old_library.as_ref(), &target, was_healthy) {
                    if target == LibrarySelection::ConnectCloud {
                        backend::stop_for_library_change(app);
                        set_selection(app, None);
                        show_notice(app, "无法打开连接页，请查看日志。");
                    } else {
                        backend::report_start_failure(app, &failure);
                    }
                    return Err("新图库没有启动。".to_string());
                }
                backend::stop_for_library_change(app);
                "新图库没有启动，详见日志。".to_string()
            }
        },
        Err(err) => err,
    };
    restore_old();
    if was_healthy {
        backend::restart_current_async(app);
        show_native_error(app, &format!("无法切换图库：{error}\n已继续使用原来的图库。"));
    } else {
        eval_notice(app, &error, "error");
    }
    Err(error)
}

fn set_selection(app: &AppHandle, selection: Option<LibrarySelection>) {
    let state = app.state::<BackendState>();
    let mut config = state.config.write().unwrap_or_else(|p| p.into_inner());
    config.library = selection;
}

#[cfg(debug_assertions)]
fn debug_pick_path() -> Option<PathBuf> {
    nonempty_env("IMAGEN_DEV_PICK_PATH").map(PathBuf::from).and_then(|p| {
        if p.is_absolute() {
            Some(p)
        } else {
            env::current_dir().ok().map(|cwd| cwd.join(p))
        }
    })
}

#[cfg(not(debug_assertions))]
fn debug_pick_path() -> Option<PathBuf> {
    None
}

#[cfg(debug_assertions)]
pub fn auto_pick_action() -> Option<LibraryMode> {
    nonempty_env("IMAGEN_DEV_LIBRARY_ACTION")
        .as_deref()
        .and_then(LibraryMode::parse)
        .filter(|mode| matches!(mode, LibraryMode::Existing | LibraryMode::Create))
}

#[cfg(not(debug_assertions))]
pub fn auto_pick_action() -> Option<LibraryMode> {
    None
}

#[cfg(debug_assertions)]
pub fn auto_change_action() -> Option<LibraryMode> {
    nonempty_env("IMAGEN_DEV_LIBRARY_CHANGE")
        .as_deref()
        .and_then(LibraryMode::parse)
        .filter(|mode| matches!(mode, LibraryMode::Existing | LibraryMode::Create))
}

pub fn navigate_auto_pick(app: &AppHandle, mode: LibraryMode) {
    navigate(app, library_url(&format!("auto={}", mode.as_str())));
}

#[cfg(debug_assertions)]
pub fn navigate_auto_change(app: &AppHandle, mode: LibraryMode) {
    let path = {
        let state = app.state::<BackendState>();
        let config = state
            .config
            .read()
            .unwrap_or_else(|p| p.into_inner());
        config.library.clone()
    };
    let mut query = format!("change=1&auto={}", mode.as_str());
    if let Some(selection) = path {
        query.push('&');
        query.push_str(&selection_query(app, &selection));
    }
    navigate(app, library_url(&query));
}

pub fn maybe_auto_change(app: &AppHandle) {
    #[cfg(debug_assertions)]
    {
        if let Some(mode) = auto_change_action() {
            let state = app.state::<BackendState>();
            if !state.auto_change_done.swap(true, std::sync::atomic::Ordering::SeqCst) {
                navigate_auto_change(app, mode);
            }
        }
    }
    #[cfg(not(debug_assertions))]
    {
        let _ = app;
    }
}

pub fn choose_library(app: AppHandle, mode: String) -> Result<(), String> {
    let mode = LibraryMode::parse(&mode)
        .filter(|mode| matches!(mode, LibraryMode::Existing | LibraryMode::Create))
        .ok_or_else(|| format!("无效的图库模式：{mode}"))?;

    if let Some(path) = debug_pick_path() {
        let handle = app.clone();
        thread::spawn(move || {
            if let Err(err) = apply_selection(&handle, path, mode) {
                backend::log_line(&handle, &format!("library selection failed: {err}"));
            }
        });
        return Ok(());
    }

    let handle = app.clone();
    app.dialog()
        .file()
        .set_title(match mode {
            LibraryMode::Create => "选择空文件夹以新建 Imagen 图库",
            _ => "选择已有的 Imagen 图库",
        })
        .pick_folder(move |picked| match picked.and_then(|p| p.into_path().ok()) {
            Some(path) => {
                let handle = handle.clone();
                thread::spawn(move || {
                    if let Err(err) = apply_selection(&handle, path, mode) {
                        backend::log_line(&handle, &format!("library selection failed: {err}"));
                    }
                });
            }
            None => {
                finish_library_change(&handle);
                eval_notice(&handle, "已取消选择。", "info");
            }
        });
    Ok(())
}

pub fn retry_library(app: AppHandle) -> Result<(), String> {
    finish_library_change(&app);
    let (config_path, library) = {
        let state = app.state::<BackendState>();
        let config = state
            .config
            .read()
            .unwrap_or_else(|p| p.into_inner());
        (config.config_path.clone(), config.library.clone())
    };
    let target = if let Some(library) = library {
        if backend::is_healthy(&app) {
            backend::navigate_to_app(&app);
            return Ok(());
        }
        match library {
            LibrarySelection::Local { path, .. } => LibrarySelection::Local {
                path,
                mode: LibraryMode::Existing,
            },
            other => other,
        }
    } else {
        let Some(config_file) = config_path else {
            eval_notice(&app, "没有可重试的配置文件。", "error");
            return Ok(());
        };
        match read_config(&config_file) {
            Ok(Some(config)) => match selection_from_config(config) {
                Some(target) => target,
                None => {
                    eval_notice(&app, "配置缺少图库信息。", "error");
                    return Ok(());
                }
            },
            Ok(None) => {
                eval_notice(&app, "配置文件不存在。", "error");
                return Ok(());
            }
            Err(err) => {
                eval_notice(&app, &err, "error");
                return Ok(());
            }
        }
    };
    thread::spawn(move || {
        if let Err(err) = apply_target(&app, target) {
            backend::log_line(&app, &format!("library retry failed: {err}"));
        }
    });
    Ok(())
}

/// `cloud` wins over `library` (D8: the latter is kept for older versions).
fn selection_from_config(config: DesktopConfigData) -> Option<LibrarySelection> {
    match (config.cloud, config.library) {
        (Some(id), _) => Some(LibrarySelection::Cloud(id)),
        (None, Some(path)) => Some(LibrarySelection::Local {
            path,
            mode: LibraryMode::Existing,
        }),
        (None, None) => None,
    }
}

pub fn reveal_config(app: AppHandle) -> Result<(), String> {
    let config_path = {
        let state = app.state::<BackendState>();
        let config = state
            .config
            .read()
            .unwrap_or_else(|p| p.into_inner());
        config.config_path.clone()
    };
    let Some(path) = config_path else {
        return Err("当前测试模式没有配置文件。".to_string());
    };
    let status = Command::new("open")
        .arg("-R")
        .arg(&path)
        .status()
        .map_err(|e| format!("无法打开 Finder：{e}"))?;
    if !status.success() {
        if let Some(parent) = path.parent() {
            let parent_status = Command::new("open")
                .arg(parent)
                .status()
                .map_err(|e| format!("无法打开 Finder：{e}"))?;
            if parent_status.success() {
                return Ok(());
            }
        }
        return Err(format!("Finder 返回失败：{status}"));
    }
    Ok(())
}

pub fn return_to_current(app: AppHandle) -> Result<(), String> {
    finish_library_change(&app);
    if backend::is_healthy(&app) {
        backend::navigate_to_app(&app);
        Ok(())
    } else {
        Err("当前图库的后端未运行。".to_string())
    }
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Recently opened libraries from `ui.json`, newest first. Empty in data-dir
/// test mode (no `ui.json`).
pub fn recent_libraries(app: &AppHandle) -> Vec<(PathBuf, u64)> {
    let Some(path) = ui_store::ui_path(app) else {
        return Vec::new();
    };
    let Some(map) = ui_store::read_object(&path) else {
        return Vec::new();
    };
    map.get(RECENT_KEY)
        .and_then(serde_json::Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| {
                    let raw = item.get("path")?.as_str()?;
                    let path = PathBuf::from(raw);
                    path.is_absolute().then(|| {
                        let at = item.get("opened_at").and_then(serde_json::Value::as_u64);
                        (path, at.unwrap_or(0))
                    })
                })
                .take(MAX_RECENT)
                .collect()
        })
        .unwrap_or_default()
}

/// Move `library` to the front of the recent list (called once its backend is
/// healthy).
pub fn record_recent(app: &AppHandle, library: &Path) {
    let Some(ui) = ui_store::ui_path(app) else {
        return;
    };
    let mut list = recent_libraries(app);
    list.retain(|(path, _)| path != library);
    list.insert(0, (library.to_path_buf(), now_secs()));
    list.truncate(MAX_RECENT);
    let value: Vec<serde_json::Value> = list
        .iter()
        .map(|(path, at)| json!({ "path": path.to_string_lossy(), "opened_at": at }))
        .collect();
    if let Err(err) = ui_store::update(&ui, |map| {
        map.insert(RECENT_KEY.to_string(), serde_json::Value::Array(value));
    }) {
        backend::log_line(app, &format!("recent libraries write failed: {err}"));
    }
    refresh_recent_menu(app);
}

/// The open *local* library, if that is what is open.
fn current_library(app: &AppHandle) -> Option<PathBuf> {
    current_selection(app)?.local_path().map(Path::to_path_buf)
}

/// Rebuild App menu › 打开最近的图库 from ui.json. The current library is
/// shown checked and disabled; a missing folder is disabled.
pub fn refresh_recent_menu(app: &AppHandle) {
    let Some(menu) = app.menu() else {
        return;
    };
    // `get` only looks one level down; the submenu sits inside the app menu.
    let found = menu.items().ok().and_then(|items| {
        items.iter().find_map(|top| {
            top.as_submenu()
                .and_then(|sub| sub.get(RECENT_MENU_ID))
                .and_then(|kind| kind.as_submenu().cloned())
        })
    });
    let Some(submenu) = found else {
        backend::log_line(app, "recent menu missing");
        return;
    };
    let result = (|| -> tauri::Result<()> {
        let submenu = &submenu;
        for item in submenu.items()? {
            submenu.remove(&item)?;
        }
        let current = current_library(app).and_then(|p| fs::canonicalize(p).ok());
        let recents = recent_libraries(app);
        for (index, (path, _)) in recents.iter().enumerate() {
            let name = path
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_else(|| path.to_string_lossy().into_owned());
            let label = format!("{name}  —  {}", path.display());
            let is_current = current.is_some() && fs::canonicalize(path).ok() == current;
            let exists = path.join("app.db").is_file();
            let item = CheckMenuItem::with_id(
                app,
                format!("{RECENT_MENU_ID}/{index}"),
                label,
                exists && !is_current,
                is_current,
                None::<&str>,
            )?;
            submenu.append(&item)?;
        }
        let clouds = cloud_libraries(app);
        let open_cloud = current_selection(app);
        let open_cloud = open_cloud.as_ref().and_then(LibrarySelection::cloud_id);
        if !recents.is_empty() && !clouds.is_empty() {
            submenu.append(&PredefinedMenuItem::separator(app)?)?;
        }
        for entry in &clouds {
            let is_current = open_cloud == Some(entry.id.as_str());
            let label = format!("{}  —  {} (Cloud)", entry.name, url_host(&entry.url));
            let item = CheckMenuItem::with_id(
                app,
                format!("{CLOUD_MENU_ID}/{}", entry.id),
                label,
                !is_current,
                is_current,
                None::<&str>,
            )?;
            submenu.append(&item)?;
        }
        submenu.set_enabled(!recents.is_empty() || !clouds.is_empty())?;
        backend::log_line(
            app,
            &format!("recent menu: {} local, {} cloud", recents.len(), clouds.len()),
        );
        Ok(())
    })();
    if let Err(err) = result {
        backend::log_line(app, &format!("recent menu refresh failed: {err}"));
    }
}

/// `cloud.json` is written by the backend, not the shell: rebuild the menu when
/// it changes (a library added or removed in Settings).
pub fn refresh_menu_if_cloud_changed(app: &AppHandle) {
    static LAST: Mutex<Option<SystemTime>> = Mutex::new(None);
    let modified = ui_store::cloud_path(app)
        .and_then(|path| fs::metadata(path).ok())
        .and_then(|meta| meta.modified().ok());
    {
        let mut last = LAST.lock().unwrap_or_else(|p| p.into_inner());
        if *last == modified {
            return;
        }
        *last = modified;
    }
    refresh_recent_menu(app);
}

/// Recent index from Settings, the menu, or the action URL: one switch at a time.
fn open_recent_guarded(app: &AppHandle, index: usize) {
    let state = app.state::<BackendState>();
    if state
        .library_change_pending
        .swap(true, std::sync::atomic::Ordering::SeqCst)
    {
        backend::log_line(app, "library change ignored: already in progress");
        return;
    }
    if let Err(err) = open_recent(app.clone(), index) {
        finish_library_change(app);
        show_native_error(app, &err);
    }
}

/// For the startup page: name, path, last opened (unix seconds), and whether
/// the folder is reachable right now.
pub fn list_recent(app: AppHandle) -> Vec<serde_json::Value> {
    recent_libraries(&app)
        .into_iter()
        .map(|(path, at)| {
            json!({
                "path": path.to_string_lossy(),
                "display": abbreviate_home(&path, env::var("HOME").ok().as_deref()),
                "name": path.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default(),
                "opened_at": at,
                "exists": path.join("app.db").is_file(),
            })
        })
        .collect()
}

fn abbreviate_home(path: &Path, home: Option<&str>) -> String {
    if let Some(rest) = home
        .filter(|home| !home.is_empty())
        .and_then(|home| path.strip_prefix(home).ok())
    {
        return format!("~/{}", rest.display());
    }
    path.display().to_string()
}

/// A library path typed by the user (for people who don't know ⌘⇧G).
/// Accepts `~`, surrounding quotes, shell-escaped spaces, and a path to
/// `app.db` itself; the result must be an existing library.
pub fn typed_library_path(raw: &str) -> Result<PathBuf, String> {
    let mut text = raw.trim();
    for quote in ['"', '\'', '“'] {
        let close = if quote == '“' { '”' } else { quote };
        if text.len() >= 2 && text.starts_with(quote) && text.ends_with(close) {
            text = text[quote.len_utf8()..text.len() - close.len_utf8()].trim();
            break;
        }
    }
    if text.is_empty() {
        return Err("请输入图库文件夹的路径。".to_string());
    }
    let unescaped = text.replace("\\ ", " ");
    let expanded = if unescaped == "~" || unescaped.starts_with("~/") {
        let home = env::var("HOME").map_err(|_| "无法确定主目录，请输入完整路径。".to_string())?;
        PathBuf::from(home).join(unescaped.trim_start_matches('~').trim_start_matches('/'))
    } else {
        PathBuf::from(&unescaped)
    };
    if !expanded.is_absolute() {
        return Err("请输入以 / 或 ~ 开头的完整路径。".to_string());
    }
    let dir = if expanded.file_name().is_some_and(|n| n == "app.db") && expanded.is_file() {
        expanded.parent().map(Path::to_path_buf).unwrap_or(expanded)
    } else {
        expanded
    };
    validate_existing(&dir)?;
    fs::canonicalize(&dir).map_err(|e| format!("图库不可用：{}：{e}", dir.display()))
}

/// Startup page: open a typed path. Errors go back to the page inline.
pub fn open_library_path(app: AppHandle, path: String) -> Result<(), String> {
    let dir = typed_library_path(&path)?;
    switch_to(app, dir, LibraryMode::Existing);
    Ok(())
}

/// Settings: the path came from a URL, so it is validated and then confirmed
/// in a native dialog; the page alone can never switch the library.
fn open_path_from_settings(app: &AppHandle, raw: &str) {
    let dir = match typed_library_path(raw) {
        Ok(dir) => dir,
        Err(err) => {
            show_native_error(app, &err);
            return;
        }
    };
    let state = app.state::<BackendState>();
    if state
        .library_change_pending
        .swap(true, std::sync::atomic::Ordering::SeqCst)
    {
        backend::log_line(app, "library change ignored: already in progress");
        return;
    }
    let handle = app.clone();
    app.dialog()
        .message(format!("切换到这个图库？\n\n{}", dir.display()))
        .title("打开图库")
        .kind(tauri_plugin_dialog::MessageDialogKind::Info)
        .buttons(tauri_plugin_dialog::MessageDialogButtons::OkCancelCustom(
            "打开".to_string(),
            "取消".to_string(),
        ))
        .show(move |ok| {
            if ok {
                switch_to(handle, dir, LibraryMode::Existing);
            } else {
                backend::log_line(&handle, "typed library path cancelled");
                finish_library_change(&handle);
            }
        });
}

/// The `p` value of `imagen-action://open-path?p=…`, nothing else allowed.
fn open_path_param(url: &Url) -> Option<String> {
    if url.scheme() != ACTION_SCHEME
        || url.host_str() != Some(OPEN_PATH_ACTION)
        || !url.path().is_empty()
        || url.fragment().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
    {
        return None;
    }
    let mut pairs = url.query_pairs();
    let (key, value) = pairs.next()?;
    if key != "p" || pairs.next().is_some() {
        return None;
    }
    Some(value.into_owned())
}

/// Switch to a recent library by index (startup page and Settings).
pub fn open_recent(app: AppHandle, index: usize) -> Result<(), String> {
    let Some((path, _)) = recent_libraries(&app).into_iter().nth(index) else {
        return Err("最近使用列表里没有这一项。".to_string());
    };
    switch_to(app, path, LibraryMode::Existing);
    Ok(())
}

/// Consume a switch request that arrived over the LAN listener. The shell
/// re-checks the index/path pair from its own recent list; a backend bug or a
/// stale request can therefore never point it at an arbitrary folder.
pub fn open_remote_request(app: &AppHandle, index: usize, path: String, by: String) {
    let state = app.state::<BackendState>();
    if state
        .library_change_pending
        .swap(true, std::sync::atomic::Ordering::SeqCst)
    {
        backend::log_line(app, "remote library switch rejected: another change is in progress");
        return;
    }

    let requested = PathBuf::from(path);
    let candidate = recent_libraries(app)
        .into_iter()
        .nth(index)
        .map(|(path, _)| path);
    let current = current_library(app);
    let reason = if !requested.is_absolute() {
        Some("path is not absolute")
    } else if candidate.as_deref() != Some(requested.as_path()) {
        Some("path does not match the requested recent item")
    } else if current.as_deref() == Some(requested.as_path()) {
        Some("library is already open")
    } else if let Err(reason) = validate_existing(&requested) {
        backend::log_line(app, &format!("remote library switch validation: {reason}"));
        Some("library validation failed")
    } else {
        None
    };
    if let Some(reason) = reason {
        backend::log_line(app, &format!("remote library switch rejected: {reason}"));
        finish_library_change(app);
        return;
    }
    let Some(previous_path) = current else {
        backend::log_line(app, "remote library switch rejected: no current library");
        finish_library_change(app);
        return;
    };
    let name = requested
        .file_name()
        .map(|part| part.to_string_lossy().to_string())
        .filter(|part| !part.is_empty())
        .unwrap_or_else(|| requested.to_string_lossy().to_string());
    *remote_switch_notice()
        .lock()
        .unwrap_or_else(|p| p.into_inner()) = Some(RemoteSwitchNotice {
        target_path: requested.clone(),
        previous_path,
        by: by.clone(),
        name,
        at: Instant::now(),
    });
    backend::log_line(
        app,
        &format!("remote library switch by {by} -> {}", requested.display()),
    );
    switch_to(app.clone(), requested, LibraryMode::Existing);
}

/// Show the switching page, then stop/validate/start off the UI thread.
fn switch_to(app: AppHandle, path: PathBuf, mode: LibraryMode) {
    switch_target(app, LibrarySelection::Local { path, mode });
}

fn switch_target(app: AppHandle, target: LibrarySelection) {
    let query = format!("switching=1&{}", selection_query(&app, &target));
    navigate(&app, library_url(&query));
    thread::spawn(move || {
        if let Err(err) = apply_target(&app, target) {
            backend::log_line(&app, &format!("library switch failed: {err}"));
        }
    });
}

/// Claim the one-switch-at-a-time flag; false when a switch is already running.
fn begin_library_change(app: &AppHandle) -> bool {
    let busy = app
        .state::<BackendState>()
        .library_change_pending
        .swap(true, std::sync::atomic::Ordering::SeqCst);
    if busy {
        backend::log_line(app, "library change ignored: already in progress");
    }
    !busy
}

/// Switch to a cloud library listed in `cloud.json` (startup page, menu, and
/// the action URL). The open one is only brought back to the front: the
/// gateway reads the manifest and token on every request.
pub fn open_cloud(app: AppHandle, id: String) -> Result<(), String> {
    if !is_valid_library_id(&id) || find_cloud_library(&app, &id).is_none() {
        return Err("清单里没有这个云端图库。".to_string());
    }
    if backend::is_healthy(&app)
        && current_selection(&app).as_ref().and_then(LibrarySelection::cloud_id) == Some(&id)
    {
        finish_library_change(&app);
        backend::navigate_to_app(&app);
        return Ok(());
    }
    switch_target(app, LibrarySelection::Cloud(id));
    Ok(())
}

fn open_cloud_guarded(app: &AppHandle, id: &str) {
    if !begin_library_change(app) {
        return;
    }
    if let Err(err) = open_cloud(app.clone(), id.to_string()) {
        finish_library_change(app);
        show_native_error(app, &err);
    }
}

/// Open the connect page: on the running backend when there is one, otherwise
/// behind a gateway that is not connected to anything yet.
pub fn connect_cloud(app: AppHandle) -> Result<(), String> {
    if backend::is_healthy(&app) {
        finish_library_change(&app);
        backend::navigate_to_path(&app, CONNECT_PATH);
        return Ok(());
    }
    switch_target(app, LibrarySelection::ConnectCloud);
    Ok(())
}

/// Stop the unconnected gateway and show the startup page again.
fn leave_connect(app: &AppHandle) {
    backend::stop_for_library_change(app);
    set_selection(app, None);
    finish_library_change(app);
    navigate(app, library_url(""));
}

fn cancel_connect(app: &AppHandle) {
    if current_selection(app) == Some(LibrarySelection::ConnectCloud) {
        if !begin_library_change(app) {
            return;
        }
        let handle = app.clone();
        thread::spawn(move || leave_connect(&handle));
        return;
    }
    // A connect page opened on a running library: just go back to the app.
    let on_connect = app
        .get_webview_window("main")
        .and_then(|window| window.url().ok())
        .is_some_and(|url| url.path() == CONNECT_PATH);
    if on_connect && backend::is_healthy(app) {
        backend::navigate_to_app(app);
    }
}

/// Only an https origin from the manifest is ever handed to `open`.
fn browser_url(raw: &str) -> Option<&str> {
    let ok = raw.len() > "https://".len()
        && raw.starts_with("https://")
        && raw.chars().all(|c| !c.is_whitespace() && !c.is_control());
    ok.then_some(raw)
}

fn open_cloud_web(app: &AppHandle) {
    let Some(entry) = current_cloud(app) else {
        backend::log_line(app, "open-cloud-web ignored: no cloud library open");
        return;
    };
    let Some(url) = browser_url(&entry.url) else {
        backend::log_line(app, "open-cloud-web ignored: address is not https");
        return;
    };
    #[cfg(debug_assertions)]
    if env::var("IMAGEN_DEV_REVEAL_DRY_RUN").ok().as_deref() == Some("1") {
        backend::log_line(app, "open-cloud-web dry-run: skipped open");
        return;
    }
    if let Err(err) = Command::new("open").arg(url).status() {
        backend::log_line(app, &format!("open-cloud-web failed: {err}"));
    }
}

/// For the startup page: cloud libraries with the host to show under the name.
pub fn list_cloud(app: AppHandle) -> Vec<serde_json::Value> {
    cloud_libraries(&app)
        .into_iter()
        .map(|entry| {
            json!({
                "id": entry.id,
                "name": entry.name,
                "host": url_host(&entry.url),
                "opened_at": entry.opened_at,
            })
        })
        .collect()
}

#[derive(Debug, PartialEq, Eq)]
enum CloudAction {
    Open(String),
    Connect,
    CancelConnect,
    OpenWeb,
}

/// The cloud actions. None carries an address or a token.
fn cloud_action(url: &Url) -> Option<CloudAction> {
    for (name, action) in [
        (CONNECT_CLOUD_ACTION, CloudAction::Connect),
        (CANCEL_CONNECT_ACTION, CloudAction::CancelConnect),
        (OPEN_CLOUD_WEB_ACTION, CloudAction::OpenWeb),
    ] {
        if is_fixed_action(url, name) {
            return Some(action);
        }
    }
    if url.scheme() != ACTION_SCHEME
        || url.host_str() != Some(OPEN_CLOUD_ACTION)
        || url.query().is_some()
        || url.fragment().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
    {
        return None;
    }
    let id = url.path().strip_prefix('/')?;
    is_valid_uuid(id).then(|| CloudAction::Open(id.to_string()))
}

/// Settings › Library › Open/Create: the native dialog opens over the running
/// app; cancelling leaves everything as it was.
fn pick_from_settings(app: &AppHandle, mode: LibraryMode) {
    let state = app.state::<BackendState>();
    if state
        .library_change_pending
        .swap(true, std::sync::atomic::Ordering::SeqCst)
    {
        backend::log_line(app, "library change ignored: already in progress");
        return;
    }
    if let Some(path) = debug_pick_path() {
        switch_to(app.clone(), path, mode);
        return;
    }
    let handle = app.clone();
    app.dialog()
        .file()
        .set_title(match mode {
            LibraryMode::Create => "选择空文件夹以新建 Imagen 图库",
            _ => "选择已有的 Imagen 图库",
        })
        .pick_folder(move |picked| match picked.and_then(|p| p.into_path().ok()) {
            Some(path) => switch_to(handle, path, mode),
            None => {
                backend::log_line(&handle, "library pick cancelled from settings");
                finish_library_change(&handle);
            }
        });
}

fn recent_index(url: &Url) -> Option<usize> {
    if url.scheme() != ACTION_SCHEME
        || url.host_str() != Some(OPEN_RECENT_ACTION)
        || url.query().is_some()
        || url.fragment().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
    {
        return None;
    }
    let digits = url.path().strip_prefix('/')?;
    if digits.is_empty() || digits.len() > 2 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok()
}

/// Only fixed, parameterless actions (plus a numeric recent index) are
/// accepted. A path is never
/// parsed from this URL; the library comes from the validated config state.
fn is_fixed_action(url: &Url, action: &str) -> bool {
    url.scheme() == ACTION_SCHEME
        && url.host_str() == Some(action)
        && url.path().is_empty()
        && url.query().is_none()
        && url.fragment().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
}

pub fn handle_action_url(app: &AppHandle, url: &Url) {
    if let Some(image_id) = crate::clipboard::copy_image_id(url) {
        backend::log_line(app, &format!("imagen action: copy-image {image_id}"));
        crate::clipboard::copy_image_from_action(app, image_id);
        return;
    }
    if is_fixed_action(url, CHANGE_LIBRARY_ACTION) {
        backend::log_line(app, "imagen action: change-library");
        request_change_library(app);
        return;
    }
    if is_fixed_action(url, REVEAL_LIBRARY_ACTION) {
        backend::log_line(app, "imagen action: reveal-library");
        let handle = app.clone();
        thread::spawn(move || {
            if let Err(err) = reveal_library(&handle) {
                backend::log_line(&handle, &format!("reveal library failed: {err}"));
            }
        });
        return;
    }
    for (action, mode) in [
        (OPEN_LIBRARY_ACTION, LibraryMode::Existing),
        (CREATE_LIBRARY_ACTION, LibraryMode::Create),
    ] {
        if is_fixed_action(url, action) {
            backend::log_line(app, &format!("imagen action: {action}"));
            pick_from_settings(app, mode);
            return;
        }
    }
    if let Some(action) = cloud_action(url) {
        backend::log_line(app, &format!("imagen action: {action:?}"));
        match action {
            CloudAction::Open(id) => open_cloud_guarded(app, &id),
            CloudAction::Connect => {
                if begin_library_change(app) {
                    if let Err(err) = connect_cloud(app.clone()) {
                        finish_library_change(app);
                        show_native_error(app, &err);
                    }
                }
            }
            CloudAction::CancelConnect => cancel_connect(app),
            CloudAction::OpenWeb => {
                let handle = app.clone();
                thread::spawn(move || open_cloud_web(&handle));
            }
        }
        return;
    }
    if let Some(raw) = open_path_param(url) {
        backend::log_line(app, "imagen action: open-path");
        open_path_from_settings(app, &raw);
        return;
    }
    if let Some(index) = recent_index(url) {
        backend::log_line(app, &format!("imagen action: open-recent {index}"));
        open_recent_guarded(app, index);
        return;
    }
    backend::log_line(app, &format!("imagen action ignored: {url}"));
}

pub fn reveal_library(app: &AppHandle) -> Result<(), String> {
    let path = {
        let state = app.state::<BackendState>();
        let config = state
            .config
            .read()
            .unwrap_or_else(|p| p.into_inner());
        config.library.clone()
    };
    let path = match path {
        Some(LibrarySelection::Local { path, .. }) => path,
        // Nothing on this Mac to show for a cloud library.
        Some(_) => return Ok(()),
        None => return Err("尚未选择图库。".to_string()),
    };
    backend::log_line(app, &format!("reveal library: open -R {}", path.display()));
    #[cfg(debug_assertions)]
    if env::var("IMAGEN_DEV_REVEAL_DRY_RUN")
        .ok()
        .as_deref()
        == Some("1")
    {
        backend::log_line(app, "reveal library dry-run: skipped open");
        return Ok(());
    }
    let status = Command::new("open")
        .arg("-R")
        .arg(&path)
        .status()
        .map_err(|e| format!("无法打开 Finder：{e}"))?;
    if !status.success() {
        return Err(format!("Finder 返回失败：{status}"));
    }
    Ok(())
}

/// Whether the open local library is being uploaded to the cloud right now.
fn upload_running(app: &AppHandle) -> bool {
    backend::http_json(backend::port(app), "GET", "/api/cloud-upload", None)
        .is_some_and(|(status, body)| status == 200 && body["state"] == "running")
}

/// The app menu can leave a library without the page being asked, so the
/// warning that the page shows is repeated natively here.
fn unless_upload_interrupted(app: &AppHandle, then: impl FnOnce(&AppHandle) + Send + 'static) {
    if !upload_running(app) {
        then(app);
        return;
    }
    let english = crate::tray::state(app).lang.as_deref() == Some("en");
    let (title, message, go, cancel) = if english {
        (
            "Switch library",
            "The upload will stop. You can continue it when you come back to this library.",
            "Switch",
            "Cancel",
        )
    } else {
        ("切换图库", "上传会中断，回到这个库后可以继续。", "切换", "取消")
    };
    let handle = app.clone();
    app.dialog()
        .message(message)
        .title(title)
        .kind(tauri_plugin_dialog::MessageDialogKind::Warning)
        .buttons(tauri_plugin_dialog::MessageDialogButtons::OkCancelCustom(
            go.to_string(),
            cancel.to_string(),
        ))
        .show(move |ok| {
            if ok {
                then(&handle);
            }
        });
}

pub fn handle_menu_event(app: &AppHandle, event: MenuEvent) {
    if event.id() == CHANGE_LIBRARY_MENU_ID {
        unless_upload_interrupted(app, request_change_library);
        return;
    }
    if let Some(id) = event
        .id()
        .as_ref()
        .strip_prefix(CLOUD_MENU_ID)
        .and_then(|rest| rest.strip_prefix('/'))
    {
        backend::log_line(app, &format!("menu: open-cloud {id}"));
        open_cloud_guarded(app, id);
        refresh_recent_menu(app);
        return;
    }
    if let Some(index) = event
        .id()
        .as_ref()
        .strip_prefix(RECENT_MENU_ID)
        .and_then(|rest| rest.strip_prefix('/'))
        .and_then(|n| n.parse::<usize>().ok())
    {
        backend::log_line(app, &format!("menu: open-recent {index}"));
        // A CheckMenuItem toggles itself on click; the rebuild after the
        // switch (or right now on refusal) puts the marks back.
        unless_upload_interrupted(app, move |app| open_recent_guarded(app, index));
        refresh_recent_menu(app);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn library(dir: &Path) {
        fs::create_dir_all(dir).unwrap();
        let mut f = File::create(dir.join("app.db")).unwrap();
        f.write_all(SQLITE_HEADER).unwrap();
    }

    #[test]
    fn typed_path_variants() {
        let root = env::temp_dir().join(format!("imagen-typed-{}", std::process::id()));
        let lib = root.join("My Library");
        library(&lib);
        let want = fs::canonicalize(&lib).unwrap();
        let plain = lib.to_string_lossy().to_string();
        for raw in [
            plain.clone(),
            format!("  {plain}  "),
            format!("\"{plain}\""),
            format!("'{plain}'"),
            plain.replace(' ', "\\ "),
            format!("{plain}/app.db"),
        ] {
            assert_eq!(typed_library_path(&raw).unwrap(), want, "{raw}");
        }
        assert!(typed_library_path("").is_err());
        assert!(typed_library_path("relative/dir").is_err());
        assert!(typed_library_path(&root.to_string_lossy()).is_err());
        let _ = fs::remove_dir_all(&root);
    }

    const ID: &str = "0f8b6c1e-2d3a-4b5c-9d7e-1a2b3c4d5e6f";

    fn action(raw: &str) -> Option<CloudAction> {
        cloud_action(&Url::parse(raw).unwrap())
    }

    #[test]
    fn cloud_action_urls() {
        assert_eq!(
            action(&format!("imagen-action://open-cloud/{ID}")),
            Some(CloudAction::Open(ID.to_string()))
        );
        assert_eq!(action("imagen-action://connect-cloud"), Some(CloudAction::Connect));
        assert_eq!(
            action("imagen-action://cancel-connect"),
            Some(CloudAction::CancelConnect)
        );
        assert_eq!(action("imagen-action://open-cloud-web"), Some(CloudAction::OpenWeb));
        for bad in [
            "imagen-action://open-cloud".to_string(),
            "imagen-action://open-cloud/".to_string(),
            "imagen-action://open-cloud/abc".to_string(),
            format!("imagen-action://open-cloud/{ID}/x"),
            format!("imagen-action://open-cloud/{ID}?token=x"),
            format!("imagen-action://open-cloud/{ID}#x"),
            format!("imagen-action://user@open-cloud/{ID}"),
            format!("imagen-action://open-cloud:1/{ID}"),
            format!("https://open-cloud/{ID}"),
            "imagen-action://connect-cloud?url=https://imagen.example.com".to_string(),
            "imagen-action://connect-cloud/x".to_string(),
            "imagen-action://open-cloud-web?u=https://imagen.example.com".to_string(),
            "imagen-action://cancel-connect/x".to_string(),
        ] {
            assert_eq!(action(&bad), None, "{bad}");
        }
    }

    #[test]
    fn only_https_addresses_reach_the_browser() {
        assert!(browser_url("https://imagen.example.com").is_some());
        for bad in [
            "",
            "https://",
            "http://imagen.example.com",
            "file:///etc/hosts",
            "-a Calculator",
            "https://imagen.example.com x",
        ] {
            assert!(browser_url(bad).is_none(), "{bad}");
        }
        assert_eq!(url_host("https://imagen.example.com"), "imagen.example.com");
        assert_eq!(url_host("http://localhost:47940"), "localhost:47940");
    }

    struct Scratch(PathBuf);

    impl Scratch {
        fn new(name: &str) -> Self {
            let dir = env::temp_dir().join(format!("imagen-{name}-{}", std::process::id()));
            fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
        fn write(&self, name: &str, body: &str) -> PathBuf {
            let path = self.0.join(name);
            fs::write(&path, body).unwrap();
            path
        }
    }

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// What v0.3.6 reads: version 1 and an absolute `library` string.
    fn legacy_library(path: &Path) -> Option<String> {
        let value: serde_json::Value = serde_json::from_slice(&fs::read(path).ok()?).ok()?;
        (value.get("version")?.as_u64()? == 1)
            .then(|| value.get("library")?.as_str().map(str::to_string))
            .flatten()
    }

    #[test]
    fn old_config_still_reads() {
        let dir = Scratch::new("config-old");
        let path = dir.write("desktop.json", r#"{"version":1,"library":"/tmp/lib"}"#);
        let config = read_config(&path).unwrap().unwrap();
        assert_eq!(config.library, Some(PathBuf::from("/tmp/lib")));
        assert_eq!(config.cloud, None);
        assert_eq!(
            selection_from_config(config),
            Some(LibrarySelection::Local {
                path: PathBuf::from("/tmp/lib"),
                mode: LibraryMode::Existing
            })
        );
    }

    #[test]
    fn cloud_config_keeps_the_local_library_for_older_versions() {
        let dir = Scratch::new("config-cloud");
        let path = dir.0.join("desktop.json");
        write_config(&path, Path::new("/tmp/lib")).unwrap();
        write_cloud_config(&path, ID).unwrap();
        assert_eq!(legacy_library(&path).as_deref(), Some("/tmp/lib"));
        let config = read_config(&path).unwrap().unwrap();
        assert_eq!(
            selection_from_config(config),
            Some(LibrarySelection::Cloud(ID.to_string()))
        );
        // Back to local: the cloud field goes away.
        write_config(&path, Path::new("/tmp/other")).unwrap();
        let config = read_config(&path).unwrap().unwrap();
        assert_eq!(config.cloud, None);
        assert_eq!(config.library, Some(PathBuf::from("/tmp/other")));
    }

    #[test]
    fn cloud_only_config_and_bad_values() {
        let dir = Scratch::new("config-bad");
        let path = dir.0.join("desktop.json");
        write_cloud_config(&path, ID).unwrap();
        let config = read_config(&path).unwrap().unwrap();
        assert_eq!((config.library, config.cloud.as_deref()), (None, Some(ID)));
        assert!(write_cloud_config(&path, "../x").is_err());
        for bad in [
            r#"{"version":1}"#,
            r#"{"version":1,"cloud":"../x"}"#,
            r#"{"version":1,"cloud":7}"#,
            r#"{"version":1,"library":"relative"}"#,
            r#"{"version":2,"library":"/tmp/lib"}"#,
        ] {
            let path = dir.write("bad.json", bad);
            assert!(read_config(&path).is_err(), "{bad}");
        }
    }

    #[test]
    fn cloud_manifest_is_read_defensively() {
        let dir = Scratch::new("manifest");
        assert!(read_cloud_libraries_from_path(&dir.0.join("none.json")).is_empty());
        assert!(read_cloud_libraries_from_path(&dir.write("c.json", "not json")).is_empty());
        let path = dir.write(
            "cloud.json",
            &format!(
                r#"{{"version":1,"libraries":[
                    {{"id":"{ID}","name":"Studio cloud","url":"https://imagen.example.com/",
                      "opened_at":"1970-01-02T01:00:00+01:00"}},
                    {{"id":"{ID}","url":"https://dup.example.com"}},
                    {{"id":"../x","url":"https://bad.example.com"}},
                    {{"id":"no-url"}}
                ]}}"#
            ),
        );
        assert_eq!(
            read_cloud_libraries_from_path(&path),
            vec![CloudLibraryEntry {
                id: ID.to_string(),
                name: "Studio cloud".to_string(),
                url: "https://imagen.example.com".to_string(),
                opened_at: 86_400,
            }]
        );
    }

    #[test]
    fn failed_cloud_switches_go_back() {
        let local = LibrarySelection::Local {
            path: PathBuf::from("/tmp/lib"),
            mode: LibraryMode::Existing,
        };
        let cloud = LibrarySelection::Cloud(ID.to_string());
        assert!(revert_on_failed_start(Some(&local), &cloud, true));
        assert!(revert_on_failed_start(Some(&cloud), &local, true));
        assert!(!revert_on_failed_start(Some(&local), &local, true));
        assert!(!revert_on_failed_start(Some(&local), &cloud, false));
        assert!(!revert_on_failed_start(None, &cloud, true));
    }

    #[test]
    fn home_is_abbreviated() {
        let path = Path::new("/Users/x/Pictures/Studio");
        assert_eq!(abbreviate_home(path, Some("/Users/x")), "~/Pictures/Studio");
        assert_eq!(abbreviate_home(path, Some("/Users/y")), "/Users/x/Pictures/Studio");
    }

    #[test]
    fn open_path_url_shape() {
        let ok = Url::parse("imagen-action://open-path?p=%2FUsers%2Fa%20b").unwrap();
        assert_eq!(open_path_param(&ok).as_deref(), Some("/Users/a b"));
        for bad in [
            "imagen-action://open-path?p=/a&x=1",
            "imagen-action://open-path?q=/a",
            "imagen-action://open-path/x?p=/a",
            "imagen-action://open-library?p=/a",
            "https://open-path?p=/a",
        ] {
            assert!(open_path_param(&Url::parse(bad).unwrap()).is_none(), "{bad}");
        }
    }
}
