use std::env;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    let target_os = env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    if target_os == "macos" {
        compile_macos_swift_bridge();
    } else if target_os == "ios" {
        compile_ios_swift_bridge();
    }

    tauri_build::build();
}

fn compile_macos_swift_bridge() {
    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    let swift_dir = manifest_dir.join("swift").join("SeraphMacBridge");
    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR"));
    let lib_path = out_dir.join("libSeraphMacBridge.a");

    let swift_files = [
        swift_dir.join("PanelController.swift"),
        swift_dir.join("HotkeyMonitor.swift"),
        swift_dir.join("AudioAndSpeechBridge.swift"),
        swift_dir.join("StatusBarController.swift"),
        swift_dir.join("KeychainBridge.swift"),
        swift_dir.join("NotificationBridge.swift"),
    ];
    for file in &swift_files {
        println!("cargo:rerun-if-changed={}", file.display());
    }

    let sdk_out = Command::new("xcrun")
        .args(["--show-sdk-path"])
        .output()
        .expect("xcrun --show-sdk-path failed");
    assert!(sdk_out.status.success(), "xcrun --show-sdk-path exited non-zero");
    let sdk_path = String::from_utf8(sdk_out.stdout)
        .expect("valid utf8 sdk path")
        .trim()
        .to_string();

    let arch = env::var("CARGO_CFG_TARGET_ARCH").unwrap_or_else(|_| "aarch64".to_string());
    let swift_target = match arch.as_str() {
        "aarch64" => "arm64-apple-macosx14.0",
        "x86_64" => "x86_64-apple-macosx14.0",
        other => panic!("unsupported macOS arch: {other}"),
    };

    let module_cache = out_dir.join("swift-module-cache");
    std::fs::create_dir_all(&module_cache).expect("create swift module cache dir");

    let mut cmd = Command::new("swiftc");
    cmd.env("CLANG_MODULE_CACHE_PATH", &module_cache)
        .args([
        "-emit-library",
        "-static",
        "-module-name",
        "SeraphMacBridge",
        "-parse-as-library",
        "-O",
        "-target",
        swift_target,
        "-sdk",
        &sdk_path,
        "-module-cache-path",
    ])
    .arg(&module_cache)
    .arg("-o")
    .arg(&lib_path);
    for file in &swift_files {
        cmd.arg(file);
    }

    let status = cmd.status().expect("failed invoking swiftc");
    assert!(status.success(), "swiftc failed with status {status}");

    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-lib=static=SeraphMacBridge");
    for framework in [
        "AppKit",
        "Carbon",
        "AVFoundation",
        "Speech",
        "CoreAudio",
        "Accelerate",
        "UserNotifications",
        "Security",
    ] {
        println!("cargo:rustc-link-lib=framework={framework}");
    }

    // Add Xcode Swift toolchain lib directory so static Swift runtime symbols resolve.
    if let Ok(tc_out) = Command::new("xcode-select").args(["-p"]).output() {
        if tc_out.status.success() {
            let dev_dir = String::from_utf8_lossy(&tc_out.stdout).trim().to_string();
            let swift_lib = PathBuf::from(&dev_dir)
                .join("Toolchains/XcodeDefault.xctoolchain/usr/lib/swift/macosx");
            if swift_lib.is_dir() {
                println!("cargo:rustc-link-search=native={}", swift_lib.display());
            }
            let sdk_swift_lib = PathBuf::from(&sdk_path).join("usr/lib/swift");
            if sdk_swift_lib.is_dir() {
                println!("cargo:rustc-link-search=native={}", sdk_swift_lib.display());
            }
        }
    }
    println!("cargo:rustc-link-arg=-Wl,-rpath,/usr/lib/swift");
}

fn compile_ios_swift_bridge() {
    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    let swift_file = manifest_dir
        .join("swift")
        .join("SeraphIosBridge")
        .join("SeraphIosBridge.swift");
    println!("cargo:rerun-if-changed={}", swift_file.display());

    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR"));
    let lib_path = out_dir.join("libSeraphIosBridge.a");

    let target_abi = env::var("CARGO_CFG_TARGET_ABI").unwrap_or_default();
    let triple = env::var("TARGET").unwrap_or_default();
    let is_sim = target_abi == "sim" || triple.contains("sim");
    let sdk_name = if is_sim { "iphonesimulator" } else { "iphoneos" };
    let swift_target = if is_sim {
        "arm64-apple-ios17.0-simulator"
    } else {
        "arm64-apple-ios17.0"
    };

    let sdk_out = Command::new("xcrun")
        .args(["--sdk", sdk_name, "--show-sdk-path"])
        .output()
        .expect("xcrun --sdk <ios> --show-sdk-path failed");
    assert!(
        sdk_out.status.success(),
        "xcrun --sdk {sdk_name} --show-sdk-path exited non-zero"
    );
    let sdk_path = String::from_utf8(sdk_out.stdout)
        .expect("valid utf8 iOS sdk path")
        .trim()
        .to_string();

    let module_cache = out_dir.join("swift-ios-module-cache");
    std::fs::create_dir_all(&module_cache).expect("create iOS swift module cache dir");

    let status = Command::new("swiftc")
        .env("CLANG_MODULE_CACHE_PATH", &module_cache)
        .args([
            "-emit-library",
            "-static",
            "-module-name",
            "SeraphIosBridge",
            "-parse-as-library",
            "-O",
            "-target",
            swift_target,
            "-sdk",
            &sdk_path,
            "-module-cache-path",
        ])
        .arg(&module_cache)
        .arg("-o")
        .arg(&lib_path)
        .arg(&swift_file)
        .status()
        .expect("failed invoking swiftc for iOS");
    assert!(status.success(), "iOS swiftc failed with status {status}");

    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-lib=static=SeraphIosBridge");
    for framework in [
        "AVFoundation",
        "Speech",
        "Accelerate",
        "UserNotifications",
        "Network",
        "Security",
        "AppIntents",
        "Foundation",
        "UIKit",
    ] {
        println!("cargo:rustc-link-lib=framework={framework}");
    }

    if let Ok(tc_out) = Command::new("xcode-select").args(["-p"]).output() {
        if tc_out.status.success() {
            let dev_dir = String::from_utf8_lossy(&tc_out.stdout).trim().to_string();
            let swift_lib = PathBuf::from(&dev_dir)
                .join(format!("Toolchains/XcodeDefault.xctoolchain/usr/lib/swift/{sdk_name}"));
            if swift_lib.is_dir() {
                println!("cargo:rustc-link-search=native={}", swift_lib.display());
            }
            let sdk_swift_lib = PathBuf::from(&sdk_path).join("usr/lib/swift");
            if sdk_swift_lib.is_dir() {
                println!("cargo:rustc-link-search=native={}", sdk_swift_lib.display());
            }
        }
    }
    println!("cargo:rustc-link-arg=-Wl,-rpath,/usr/lib/swift");
}
