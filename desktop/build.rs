fn main() {
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        let mut res = winres::WindowsResource::new();
        res.set_icon("icon.ico");
        res.set("ProductName", "植物斗争");
        res.set("FileDescription", "植物斗争 桌面版");
        if let Err(e) = res.compile() {
            println!("cargo:warning=embed icon resource failed: {e}");
        }
    }
}