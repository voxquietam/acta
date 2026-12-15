//! ACTA desktop shell.
//!
//! One window that loads the hosted web app, plus the native pieces a browser
//! tab cannot offer: a tray icon with the unread count, a global quick-create
//! hotkey, native notifications, launch at login, `acta://` deep links and
//! self-updates from GitHub Releases. See `docs/decisions/0041-desktop-app.md`.

use std::time::Duration;

use tauri::ipc::CapabilityBuilder;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt as _};
use tauri_plugin_deep_link::DeepLinkExt;
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_opener::OpenerExt;
use tauri_plugin_updater::UpdaterExt;
use url::Url;

const DEFAULT_SERVER: &str = "https://actaspace.com";
const MAIN: &str = "main";
const TRAY: &str = "main-tray";
const QUICK_CREATE_SHORTCUT: &str = "CmdOrCtrl+Alt+N";
const BRIDGE: &str = include_str!("bridge.js");

/// Hosts the window may open in place, besides the ACTA server itself.
///
/// Google sign-in redirects through these and back to the server; every
/// other foreign link goes to the system browser.
const IN_APP_HOSTS: &[&str] = &["accounts.google.com"];

/// Resolve the ACTA server the window points at.
///
/// `ACTA_SERVER_URL` at run time wins (handy against a local dev server),
/// then the same variable at build time, then production.
///
/// Returns:
///     The server origin as a parsed URL with an empty path.
fn server_url() -> Url {
    let raw = std::env::var("ACTA_SERVER_URL")
        .ok()
        .or_else(|| option_env!("ACTA_SERVER_URL").map(str::to_owned))
        .unwrap_or_else(|| DEFAULT_SERVER.to_owned());
    let mut url = Url::parse(raw.trim()).unwrap_or_else(|_| Url::parse(DEFAULT_SERVER).unwrap());
    url.set_path("/");
    url.set_query(None);
    url.set_fragment(None);
    url
}

/// Origin string (`scheme://host[:port]`) of a URL, as `location.origin` reports it.
///
/// Args:
///     url: Any absolute URL.
///
/// Returns:
///     The serialised origin.
fn origin_of(url: &Url) -> String {
    url.origin().ascii_serialization()
}

/// Map an `acta://` deep link onto a page of the server.
///
/// `acta://ksu24/projects/HRW/12` opens `<server>/ksu24/projects/HRW/12`: the
/// link's host is the first path segment, so links read like web paths.
///
/// Args:
///     server: The server origin.
///     link: The deep link the OS handed over.
///
/// Returns:
///     The page URL, or `None` when the link is not an `acta://` link.
fn deep_link_target(server: &Url, link: &Url) -> Option<Url> {
    if link.scheme() != "acta" {
        return None;
    }
    let mut path = String::new();
    if let Some(host) = link.host_str() {
        path.push('/');
        path.push_str(host);
    }
    path.push_str(link.path());
    let mut target = server.clone();
    target.set_path(if path.is_empty() { "/" } else { &path });
    target.set_query(link.query());
    Some(target)
}

/// Return the main window, if it exists.
///
/// Args:
///     app: The app handle.
fn main_window(app: &AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window(MAIN)
}

/// Bring the main window to the front, restoring it from the tray if hidden.
///
/// Args:
///     app: The app handle.
fn show_main(app: &AppHandle) {
    if let Some(window) = main_window(app) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// Show the window and open the web app's create-task modal.
///
/// Args:
///     app: The app handle.
fn quick_create(app: &AppHandle) {
    show_main(app);
    if let Some(window) = main_window(app) {
        let _ = window.eval("window.__actaDesktop && window.__actaDesktop.quickCreate()");
    }
}

/// Open the server pages that the given deep links point at.
///
/// Args:
///     app: The app handle.
///     links: Links as the OS handed them over; non-`acta://` ones are ignored.
fn open_deep_links(app: &AppHandle, links: impl IntoIterator<Item = Url>) {
    let server = server_url();
    if let Some(target) = links.into_iter().filter_map(|l| deep_link_target(&server, &l)).last() {
        show_main(app);
        if let Some(window) = main_window(app) {
            let _ = window.navigate(target);
        }
    }
}

/// Reflect the inbox unread count on the dock / taskbar badge and the tray.
///
/// Called by the injected bridge whenever the web app's inbox badge changes.
///
/// Args:
///     app: The app handle.
///     count: Unread notifications in the active workspace.
#[tauri::command]
fn set_unread(app: AppHandle, count: u32) {
    if let Some(window) = main_window(&app) {
        let _ = window.set_badge_count(if count > 0 { Some(count as i64) } else { None });
        let _ = window.set_title(&if count > 0 {
            format!("ACTA ({count})")
        } else {
            "ACTA".to_owned()
        });
    }
    if let Some(tray) = app.tray_by_id(TRAY) {
        let tip = if count > 0 {
            format!("ACTA: {count} unread")
        } else {
            "ACTA".to_owned()
        };
        let _ = tray.set_tooltip(Some(tip));
    }
}

/// Show a native notification for an inbox event.
///
/// Args:
///     app: The app handle.
///     title: Notification title.
///     body: Notification text, already reduced to plain text by the bridge.
#[tauri::command]
fn notify(app: AppHandle, title: String, body: String) {
    let _ = app.notification().builder().title(title).body(body).show();
}

/// Check GitHub Releases for a newer build and optionally install it.
///
/// Args:
///     app: The app handle.
///     install: Download, install and restart when an update exists; when
///         false only announce it with a notification.
///     announce_none: Tell the user when there is nothing to install (for
///         the manual menu action, not the silent start-up check).
async fn check_for_update(app: AppHandle, install: bool, announce_none: bool) {
    let say = |body: String| {
        let _ = app.notification().builder().title("ACTA").body(body).show();
    };
    let update = match app.updater() {
        Ok(updater) => updater.check().await,
        Err(e) => Err(e),
    };
    match update {
        Ok(Some(update)) if install => {
            say(format!("Installing ACTA {}…", update.version));
            match update.download_and_install(|_, _| {}, || {}).await {
                Ok(()) => app.restart(),
                Err(e) => say(format!("Update failed: {e}")),
            }
        }
        Ok(Some(update)) => say(format!(
            "ACTA {} is available. Choose \u{201c}Check for updates\u{201d} in the tray menu to install it.",
            update.version
        )),
        Ok(None) if announce_none => say("ACTA is up to date.".to_owned()),
        Ok(None) => {}
        Err(e) if announce_none => say(format!("Could not check for updates: {e}")),
        Err(e) => log::warn!("update check failed: {e}"),
    }
}

/// Create the tray icon and its menu.
///
/// Args:
///     app: The app handle.
///
/// Returns:
///     An error when the menu or tray cannot be created.
fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let autostart_on = app.autolaunch().is_enabled().unwrap_or(false);
    let open = MenuItem::with_id(app, "open", "Open ACTA", true, None::<&str>)?;
    let create = MenuItem::with_id(app, "create", "New task", true, Some(QUICK_CREATE_SHORTCUT))?;
    let autostart = CheckMenuItem::with_id(app, "autostart", "Launch at login", true, autostart_on, None::<&str>)?;
    let update = MenuItem::with_id(app, "update", "Check for updates", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "Quit ACTA", true, None::<&str>)?;
    let sep = || PredefinedMenuItem::separator(app);
    let menu = Menu::with_items(app, &[&open, &create, &sep()?, &autostart, &update, &sep()?, &quit])?;

    let autostart_item = autostart.clone();
    let mut builder = TrayIconBuilder::with_id(TRAY)
        .tooltip("ACTA")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(move |app, event| match event.id().as_ref() {
            "open" => show_main(app),
            "create" => quick_create(app),
            "autostart" => {
                let launcher = app.autolaunch();
                let enable = !launcher.is_enabled().unwrap_or(false);
                let _ = if enable { launcher.enable() } else { launcher.disable() };
                let _ = autostart_item.set_checked(launcher.is_enabled().unwrap_or(enable));
            }
            "update" => {
                tauri::async_runtime::spawn(check_for_update(app.clone(), true, true));
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

/// Create the main window pointing at the server, with the bridge injected.
///
/// Args:
///     app: The app handle.
///     server: The server origin.
///
/// Returns:
///     An error when the window cannot be created.
fn build_window(app: &AppHandle, server: &Url) -> tauri::Result<()> {
    let origin = origin_of(server);
    let bridge = BRIDGE.replace("__ACTA_ORIGIN__", &origin);
    let nav_origin = origin.clone();
    let nav_app = app.clone();
    WebviewWindowBuilder::new(app, MAIN, WebviewUrl::External(server.clone()))
        .title("ACTA")
        .inner_size(1360.0, 860.0)
        .min_inner_size(900.0, 600.0)
        .initialization_script(&bridge)
        .on_navigation(move |url| {
            let host = url.host_str().unwrap_or_default();
            let in_app = origin_of(url) == nav_origin
                || IN_APP_HOSTS.contains(&host)
                || matches!(url.scheme(), "tauri" | "about" | "data" | "blob")
                || host == "tauri.localhost";
            if !in_app && matches!(url.scheme(), "http" | "https" | "mailto") {
                let _ = nav_app.opener().open_url(url.as_str(), None::<&str>);
            }
            in_app
        })
        .build()?;
    Ok(())
}

/// Grant the server origin the two bridge commands, and nothing else.
///
/// Remote pages get no IPC by default. The grant is built at run time so a
/// self-hosted server set through `ACTA_SERVER_URL` works too.
///
/// Args:
///     app: The app handle.
///     server: The server origin.
///
/// Returns:
///     An error when the capability is rejected.
fn grant_server_ipc(app: &AppHandle, server: &Url) -> tauri::Result<()> {
    app.add_capability(
        CapabilityBuilder::new("acta-server")
            .remote(format!("{}/*", origin_of(server)))
            .window(MAIN)
            .permission("allow-set-unread")
            .permission("allow-notify"),
    )
}

/// Build and run the desktop app.
#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let shortcut_plugin = tauri_plugin_global_shortcut::Builder::new()
        .with_handler(|app, _shortcut, event| {
            if event.state() == tauri_plugin_global_shortcut::ShortcutState::Pressed {
                quick_create(app);
            }
        })
        .build();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            show_main(app);
            open_deep_links(app, argv.iter().filter_map(|a| Url::parse(a).ok()));
        }))
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_window_state::Builder::default().build())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_autostart::init(MacosLauncher::LaunchAgent, None))
        .plugin(shortcut_plugin)
        .invoke_handler(tauri::generate_handler![set_unread, notify])
        .setup(|app| {
            let handle = app.handle().clone();
            let server = server_url();
            grant_server_ipc(&handle, &server)?;
            build_window(&handle, &server)?;
            build_tray(&handle)?;

            {
                use tauri_plugin_global_shortcut::GlobalShortcutExt;
                if let Err(e) = handle.global_shortcut().register(QUICK_CREATE_SHORTCUT) {
                    log::warn!("quick-create shortcut unavailable: {e}");
                }
            }

            // AppImage and portable builds are not registered by an installer,
            // so claim the scheme at run time; installers already did it.
            #[cfg(any(target_os = "linux", all(debug_assertions, windows)))]
            let _ = handle.deep_link().register_all();

            if let Ok(Some(links)) = handle.deep_link().get_current() {
                open_deep_links(&handle, links);
            }
            let link_handle = handle.clone();
            handle
                .deep_link()
                .on_open_url(move |event| open_deep_links(&link_handle, event.urls()));

            let update_handle = handle.clone();
            tauri::async_runtime::spawn(async move {
                tokio::time::sleep(Duration::from_secs(15)).await;
                check_for_update(update_handle, false, false).await;
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            // Closing the window keeps the app in the tray so notifications and
            // the hotkey keep working; "Quit ACTA" in the tray really exits.
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == MAIN {
                    let _ = window.hide();
                    api.prevent_close();
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building the ACTA desktop app");

    app.run(|app, event| {
        #[cfg(target_os = "macos")]
        if let tauri::RunEvent::Reopen { .. } = event {
            show_main(app);
        }
        let _ = (app, event);
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deep_link_maps_host_and_path_onto_the_server() {
        let server = Url::parse("https://actaspace.com/").unwrap();
        let link = Url::parse("acta://ksu24/projects/HRW/12?tab=activity").unwrap();
        let target = deep_link_target(&server, &link).unwrap();
        assert_eq!(
            target.as_str(),
            "https://actaspace.com/ksu24/projects/HRW/12?tab=activity"
        );
    }

    #[test]
    fn deep_link_without_a_host_opens_the_path() {
        let server = Url::parse("https://actaspace.com/").unwrap();
        let target = deep_link_target(&server, &Url::parse("acta:///inbox/").unwrap()).unwrap();
        assert_eq!(target.as_str(), "https://actaspace.com/inbox/");
    }

    #[test]
    fn deep_link_ignores_other_schemes() {
        let server = Url::parse("https://actaspace.com/").unwrap();
        assert!(deep_link_target(&server, &Url::parse("https://evil.example/x").unwrap()).is_none());
    }

    #[test]
    fn deep_link_cannot_leave_the_server_origin() {
        let server = Url::parse("https://actaspace.com/").unwrap();
        let link = Url::parse("acta://evil.example/@other.host/x").unwrap();
        let target = deep_link_target(&server, &link).unwrap();
        assert_eq!(origin_of(&target), "https://actaspace.com");
    }

    #[test]
    fn origin_matches_location_origin() {
        assert_eq!(
            origin_of(&Url::parse("http://localhost:8001/x").unwrap()),
            "http://localhost:8001"
        );
        assert_eq!(
            origin_of(&Url::parse("https://actaspace.com/a/b").unwrap()),
            "https://actaspace.com"
        );
    }
}
