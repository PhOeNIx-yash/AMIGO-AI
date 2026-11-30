#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

static OVERLAY_VISIBLE: AtomicBool = AtomicBool::new(false);
static OVERLAY_HOT: AtomicBool = AtomicBool::new(false);

#[tauri::command]
fn set_hot(window: WebviewWindow, hot: bool) {
    if OVERLAY_HOT.swap(hot, Ordering::Relaxed) != hot {
        let _ = window.set_ignore_cursor_events(!hot);
    }
}

#[tauri::command]
fn set_typing(window: WebviewWindow, typing: bool) {
    let _ = window.set_focusable(typing);
    if typing {
        let _ = window.set_focus();
    }
}

#[tauri::command]
fn set_hit_rects(_window: WebviewWindow, _rects: Vec<f64>) {}

#[tauri::command]
fn buddy(_app: AppHandle, _window: WebviewWindow, _msg: serde_json::Value) -> bool {
    false
}

#[tauri::command]
fn ink_wait(_on: bool) {}

#[tauri::command]
fn sidecar_send(_msg: serde_json::Value) {}

#[cfg(windows)]
mod win_api {
    #[repr(C)]
    pub struct POINT {
        pub x: i32,
        pub y: i32,
    }

    #[link(name = "user32")]
    extern "system" {
        fn GetCursorPos(lpPoint: *mut POINT) -> i32;
        fn GetForegroundWindow() -> isize;
        fn GetWindowTextLengthW(hWnd: isize) -> i32;
        fn GetWindowTextW(hWnd: isize, lpString: *mut u16, nMaxCount: i32) -> i32;
    }

    pub fn cursor_pos() -> Option<(i32, i32)> {
        let mut pt = POINT { x: 0, y: 0 };
        unsafe {
            if GetCursorPos(&mut pt) != 0 {
                Some((pt.x, pt.y))
            } else {
                None
            }
        }
    }

    pub fn foreground_title() -> String {
        unsafe {
            let hwnd = GetForegroundWindow();
            if hwnd == 0 {
                return String::new();
            }
            let len = GetWindowTextLengthW(hwnd);
            if len <= 0 {
                return String::new();
            }
            let mut buf = vec![0u16; (len + 1) as usize];
            let read = GetWindowTextW(hwnd, buf.as_mut_ptr(), len + 1);
            if read <= 0 {
                return String::new();
            }
            String::from_utf16_lossy(&buf[..read as usize])
        }
    }
}

#[cfg(not(windows))]
mod win_api {
    pub fn cursor_pos() -> Option<(i32, i32)> {
        None
    }
    pub fn foreground_title() -> String {
        String::new()
    }
}

/// Lightweight HTTP GET /api/ui/focus over loopback. Returns `Some(focused)` or `None` if server down.
fn poll_ui_focus(port: u16) -> Option<bool> {
    let addr: SocketAddr = format!("127.0.0.1:{port}").parse().ok()?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(250)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(300)));
    let req = format!(
        "GET /api/ui/focus HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(req.as_bytes()).ok()?;
    let mut raw = String::new();
    let _ = stream.read_to_string(&mut raw);
    let body = raw.split("\r\n\r\n").nth(1)?;
    let val: serde_json::Value = serde_json::from_str(body.trim()).ok()?;
    Some(val.get("focused").and_then(|v| v.as_bool()).unwrap_or(false))
}

fn should_show(main_ui_focused: bool, fg_title: &str) -> bool {
    if main_ui_focused {
        return false;
    }
    let low = fg_title.to_lowercase();
    if low.contains("amigo") && (low.contains("assistant") || low.contains("127.0.0.1") || low.contains("localhost")) {
        return false;
    }
    true
}

fn main() {
    let port: u16 = std::env::args()
        .nth(1)
        .and_then(|s| s.parse().ok())
        .or_else(|| std::env::var("AMIGO_PORT").ok().and_then(|s| s.parse().ok()))
        .unwrap_or(5000);

    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            set_hot,
            set_typing,
            set_hit_rects,
            buddy,
            ink_wait,
            sidecar_send
        ])
        .setup(move |app| {
            let url_str = format!("http://127.0.0.1:{port}/overlay/");
            let parsed_url: tauri::Url = url_str.parse()?;

            let monitor = app.primary_monitor()?.or_else(|| {
                app.available_monitors().ok().and_then(|mut m| m.drain(..).next())
            });

            let (origin_x, origin_y, width, height, scale) = if let Some(ref m) = monitor {
                let s = m.scale_factor();
                let pos = m.position().to_logical::<f64>(s);
                let sz = m.size().to_logical::<f64>(s);
                (pos.x, pos.y, sz.width, sz.height, s)
            } else {
                (0.0, 0.0, 1920.0, 1080.0, 1.0)
            };

            let w = WebviewWindowBuilder::new(app, "overlay", WebviewUrl::External(parsed_url))
                .title("Amigo Roamies Overlay")
                .transparent(true)
                .decorations(false)
                .shadow(false)
                .resizable(false)
                .always_on_top(true)
                .visible_on_all_workspaces(true)
                .skip_taskbar(true)
                .focused(false)
                .focusable(false)
                .visible(false)
                .position(origin_x, origin_y)
                .inner_size(width, height)
                .build()?;

            w.set_ignore_cursor_events(true)?;

            let handle = app.handle().clone();
            std::thread::spawn(move || {
                let mut last_cursor: Option<(i32, i32)> = None;
                let mut miss_count: u32 = 0;
                let mut tick: u32 = 0;

                loop {
                    std::thread::sleep(Duration::from_millis(45));
                    tick = tick.wrapping_add(1);

                    // Poll focus & server health every ~270ms (6 * 45ms)
                    if tick % 6 == 1 {
                        match poll_ui_focus(port) {
                            Some(focused) => {
                                miss_count = 0;
                                let fg = win_api::foreground_title();
                                let want = should_show(focused, &fg);
                                let was = OVERLAY_VISIBLE.load(Ordering::Relaxed);
                                if want != was {
                                    OVERLAY_VISIBLE.store(want, Ordering::Relaxed);
                                    if let Some(win) = handle.get_webview_window("overlay") {
                                        if want {
                                            let _ = win.show();
                                        } else {
                                            OVERLAY_HOT.store(false, Ordering::Relaxed);
                                            let _ = win.set_ignore_cursor_events(true);
                                            let _ = win.hide();
                                            last_cursor = None;
                                        }
                                    }
                                }
                            }
                            None => {
                                miss_count += 1;
                                if miss_count >= 22 {
                                    handle.exit(0);
                                    break;
                                }
                            }
                        }
                    }

                    // Forward cursor to host.js __roamiePtr when visible and cursor moved
                    if OVERLAY_VISIBLE.load(Ordering::Relaxed) {
                        if let Some((px, py)) = win_api::cursor_pos() {
                            if last_cursor != Some((px, py)) {
                                last_cursor = Some((px, py));
                                let lx = (px as f64) / scale - origin_x;
                                let ly = (py as f64) / scale - origin_y;
                                if let Some(win) = handle.get_webview_window("overlay") {
                                    let js = format!(
                                        "window.__roamiePtr&&window.__roamiePtr({lx:.1},{ly:.1})"
                                    );
                                    let _ = win.eval(&js);
                                }
                            }
                        }
                    }
                }
            });

            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running amigo-roamies-overlay");
}
