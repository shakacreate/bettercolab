import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import { setDesktopPort } from './services/apiClient';
import './styles/tokens.css';
import './styles/global.css';

document.documentElement.dataset.theme=localStorage.getItem('bc.appearance')==='light'?'light':'dark';

const root = ReactDOM.createRoot(document.getElementById('root')!);

function startupNotice(message: string, failed = false) {
  root.render(
    <main className="h-full grid place-items-center px-8" role={failed ? 'alert' : 'status'}>
      <div className="max-w-lg">
        <h1 className="text-xl font-semibold">{failed ? '本地服务启动失败' : '正在启动 BetterColab'}</h1>
        <p className="mt-3 text-[var(--text-secondary)]">{message}</p>
      </div>
    </main>
  );
}

async function start() {
  // Don't mount any REST or WebSocket consumers until our own sidecar is listening.
  if ('__TAURI_INTERNALS__' in window) {
    startupNotice('正在等待本地服务就绪…');
    try {
      const { invoke } = await import('@tauri-apps/api/core');
      const deadline = performance.now() + 30000;
      for (;;) {
        const port = await invoke<number | null>('backend_port');
        if (port !== null) {
          setDesktopPort(port);
          break;
        }
        if (performance.now() >= deadline) {
          startupNotice('等待本地服务已超过 30 秒。请关闭此窗口，检查临时目录的写入权限后重新打开。', true);
          return;
        }
        await new Promise(resolve => window.setTimeout(resolve, 150));
      }
    } catch (error) {
      const messages: Record<string, string> = {
        'sidecar-duplicate': 'BetterColab 已在运行。请关闭此窗口，从系统托盘打开原来的窗口。',
        'sidecar-port-busy': '没有可用的本地端口。请稍后重新打开。',
        'sidecar-port-denied': 'Windows 拒绝绑定本地端口。请检查当前运行环境的权限。',
        'sidecar-bind-failed': '无法监听本地回环地址。请检查本机网络设置后重新打开。',
      };
      startupNotice(messages[String(error)] ?? '无法确认本地服务已就绪。请检查临时目录权限，并确认主程序和后端来自同一安装包。', true);
      return;
    }
  }
  root.render(<React.StrictMode><App /></React.StrictMode>);
}

void start();
