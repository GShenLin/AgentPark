mod gui;
mod gui_dialogs;
mod http_curl;
mod install;
mod manifest;
mod runtime;
mod source;
mod win32_proc;

use install::{install, lock_installation, plan_update, recover, OFFICIAL_SOURCE, STATE};
use manifest::{atomic_json, digest_file, safe_path, MAIN, UPDATER};
use serde_json::json;
use source::{strip_verbatim_prefix, ReleaseSource};
use std::env;
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

struct CliArgs {
    root: Option<PathBuf>,
    source: Option<String>,
    action: Option<String>,
    job: Option<String>,
}

fn parse_args() -> Result<CliArgs, String> {
    let mut args = env::args().skip(1);
    let mut out = CliArgs {
        root: None,
        source: None,
        action: None,
        job: None,
    };
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--root" => {
                let val = args.next().ok_or("--root requires a value")?;
                out.root = Some(PathBuf::from(val));
            }
            "--source" => {
                out.source = Some(args.next().ok_or("--source requires a value")?);
            }
            "--action" => {
                let val = args.next().ok_or("--action requires a value")?;
                if !matches!(val.as_str(), "check" | "install" | "idle") {
                    return Err(format!("invalid --action: {val}"));
                }
                out.action = Some(val);
            }
            "--job" => {
                out.job = Some(args.next().ok_or("--job requires a value")?);
            }
            "--help" | "-h" => {
                println!("Usage: AgentParkUpdater [--root DIR] [--source URL_OR_JSON] [--action check|install|idle]");
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(out)
}

fn canonical_clean(path: &Path) -> PathBuf {
    fs::canonicalize(path)
        .map(|p| strip_verbatim_prefix(&p))
        .unwrap_or_else(|_| path.to_path_buf())
}

fn normalize_uuid_hex(job_id: &str) -> Result<String, String> {
    let hex: String = job_id.chars().filter(|&c| c != '-').collect();
    if hex.len() != 32 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(format!("invalid job id: {job_id}"));
    }
    Ok(hex.to_ascii_lowercase())
}

fn run_job(root: &Path, job_id: &str) -> Result<(), String> {
    let state = safe_path(root, STATE)?;
    let status_file = safe_path(&state, &format!("jobs/{}.json", normalize_uuid_hex(job_id)?))?;
    let res = (|| -> Result<(), String> {
        let feed = ReleaseSource::new(OFFICIAL_SOURCE)?;
        let (envelope, _) = feed.load()?;
        let result = install(
            root,
            &envelope,
            &feed,
            true,
            |progress| {
                let _ = atomic_json(&status_file, progress);
            },
            None,
        )?;
        let phase = if result.previous == result.version {
            "current"
        } else {
            "updated"
        };
        atomic_json(
            &status_file,
            &json!({
                "phase": phase,
                "version": result.version,
                "conflicts": result.conflicts,
            }),
        )?;
        Ok(())
    })();
    if let Err(ref err) = res {
        let _ = atomic_json(&status_file, &json!({ "phase": "failed", "error": err }));
    }
    res
}

fn run() -> Result<(), String> {
    let args = parse_args()?;
    let exe = canonical_clean(&env::current_exe().map_err(|e| format!("无法获取当前可执行文件路径: {e}"))?);
    let root = match args.root {
        Some(r) => Some(canonical_clean(&r)),
        None => exe
            .parent()
            .filter(|p| p.join(MAIN).is_file())
            .map(Path::to_path_buf),
    };

    if let Some(job_id) = args.job {
        let root_dir = root.ok_or("--job requires an installation")?;
        return run_job(&root_dir, &job_id);
    }

    let saved = match root {
        Some(ref r) => Some(safe_path(r, &format!("{STATE}/source.json"))?),
        None => None,
    };
    let adjacent = exe.with_file_name("latest.json");
    let source = if let Some(s) = args.source {
        s
    } else if adjacent.is_file() {
        adjacent.to_string_lossy().into_owned()
    } else if let Some(ref sfile) = saved {
        if sfile.exists() {
            let raw = fs::read(sfile).map_err(|e| format!("读取 source.json 失败: {e}"))?;
            serde_json::from_slice::<String>(&raw).unwrap_or_else(|_| OFFICIAL_SOURCE.to_string())
        } else {
            OFFICIAL_SOURCE.to_string()
        }
    } else {
        OFFICIAL_SOURCE.to_string()
    };

    let installed_exe = root
        .as_ref()
        .map(|r| {
            exe.to_string_lossy()
                .eq_ignore_ascii_case(&r.join(UPDATER).to_string_lossy())
        })
        .unwrap_or(false);

    if installed_exe && args.action.is_none() {
        let r = root.as_ref().unwrap();
        let dir = safe_path(r, &format!("{STATE}/runner"))?;
        fs::create_dir_all(&dir).map_err(|e| format!("创建 runner 目录失败: {e}"))?;
        let sum = digest_file(&exe)?;
        let runner = safe_path(&dir, &format!("{sum}.exe"))?;
        let tmp = dir.join(format!(".{sum}.{}.tmp", std::process::id()));
        fs::copy(&exe, &tmp).map_err(|e| format!("复制自举更新器失败: {e}"))?;
        let need_replace = !runner.exists()
            || digest_file(&runner).map(|h| h != sum).unwrap_or(true);
        if need_replace {
            fs::rename(&tmp, &runner).map_err(|e| {
                let _ = fs::remove_file(&tmp);
                format!("部署自举更新器失败: {e}")
            })?;
        } else {
            let _ = fs::remove_file(&tmp);
        }
        let mut cmd = Command::new(&runner);
        cmd.args(["--root", &r.to_string_lossy()]);
        if !source.is_empty() {
            cmd.args(["--source", &source]);
        }
        cmd.env("PYINSTALLER_RESET_ENVIRONMENT", "1");
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NO_WINDOW);
        cmd.spawn()
            .map_err(|e| format!("启动自举更新器失败: {e}"))?;
        return Ok(());
    }

    if args.action.is_none() {
        gui::show(root.as_deref(), &source);
        return Ok(());
    }

    let action = args.action.unwrap();
    let root_dir = root.ok_or("--action requires an installation and a release source")?;
    if source.is_empty() {
        return Err("--action requires an installation and a release source".to_string());
    }
    let feed = ReleaseSource::new(&source)?;
    let (envelope, release) = feed.load()?;
    if installed_exe && action != "check" {
        if release.files.get(UPDATER).map(|e| e.sha256.as_str()) != Some(digest_file(&exe)?.as_str()) {
            return Err("此次升级需要替换更新器。请使用设置中的更新器窗口，或从离线包目录运行此命令。".to_string());
        }
    }

    let result = if action == "check" {
        let lock = lock_installation(&root_dir)?;
        recover(&root_dir, &lock.state)?;
        plan_update(&root_dir, &release)?.describe()
    } else {
        install(
            &root_dir,
            &envelope,
            &feed,
            action == "idle",
            |progress| {
                println!("{}", progress.display_zh());
                let _ = io::stdout().flush();
            },
            None,
        )?
    };
    let json_line = serde_json::to_string(&result).map_err(|e| format!("序列化输出失败: {e}"))?;
    println!("{json_line}");
    Ok(())
}

#[cfg(windows)]
fn disable_stdio_inheritance() {
    use std::os::windows::io::AsRawHandle;
    use windows::Win32::Foundation::{
        SetHandleInformation, HANDLE, HANDLE_FLAGS, HANDLE_FLAG_INHERIT,
    };

    // Keep our own stdin/stdout/stderr pipes non-inheritable so long-lived
    // children (e.g. restarted AgentPark.exe) never hold a caller's stdout
    // pipe open after the updater exits.
    for raw in [
        io::stdin().as_raw_handle(),
        io::stdout().as_raw_handle(),
        io::stderr().as_raw_handle(),
    ] {
        if !raw.is_null() {
            unsafe {
                let _ = SetHandleInformation(HANDLE(raw), HANDLE_FLAG_INHERIT.0, HANDLE_FLAGS(0));
            }
        }
    }
}

fn main() -> ExitCode {
    #[cfg(windows)]
    disable_stdio_inheritance();
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("{err}");
            ExitCode::FAILURE
        }
    }
}
