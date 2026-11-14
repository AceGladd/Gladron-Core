fn main() {
    println!("cargo:rerun-if-changed=tauri.conf.json");
    println!("cargo:rerun-if-changed=icons/icon.ico");

    #[cfg(feature = "tauri-gui")]
    tauri_build::build();
}
