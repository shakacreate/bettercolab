// 在 Windows 发布包中隐藏额外弹出的控制台窗口
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    bettercolab_lib::run();
}
