import React, { useState } from 'react';
import { DriveConsentDialog } from './components/auth/DriveConsentDialog';
import { GoogleAccountDialog } from './components/auth/GoogleAccount';
import { GpuPickerModal } from './components/compute/GpuPickerModal';
import { MobileBottomNav } from './components/layout/MobileBottomNav';
import { MobileComputeSheet } from './components/layout/MobileComputeSheet';
import { MobileHeader } from './components/layout/MobileHeader';
import { Sidebar } from './components/layout/Sidebar';
import { TopHeader } from './components/layout/TopHeader';
import { OnboardingModal } from './components/onboarding/OnboardingModal';
import { SettingsModal } from './components/settings/SettingsModal';
import { UninstallModal } from './components/warehouse/UninstallModal';
import { ManifestVerifyDrawer } from './components/warehouse/ManifestVerifyDrawer';
import { DeployLogsPage } from './pages/DeployLogsPage';
import { GalleryPage } from './pages/GalleryPage';
import { ModelWarehousePage } from './pages/ModelWarehousePage';
import { WorkspaceModes, ExportRecovery } from './components/WorkspaceModes';
import { CloudWriter } from './components/CloudWriter';
import { StudioPage } from './pages/StudioPage';
import { AppProvider, useApp } from './store/AppContext';

const MainShell: React.FC = () => {
  const { queue, jobs, preparingEnv, switchingModel, pipeline, navPage, verifyDrawerTarget, toast, dismissToast, cleanupTarget, accountOpen, backendMode, colab, cancellingConnection } = useApp();
  const [mobileComputeOpen, setMobileComputeOpen] = useState(false);

  const {language,professional,cloudBusy,setCloudBusy} = useApp();
  const [nativeActive,setNativeActive]=useState(false);
  const pro = backendMode==='live' && professional;
  const active = (backendMode==='live' && ['connected','connecting'].includes(colab.state)) || nativeActive || cloudBusy || preparingEnv || switchingModel || pipeline.overallStatus === 'running' || queue.releasing || jobs.some(j => ['running', 'queued', 'downloading_result'].includes(j.status));
  React.useEffect(() => {
    if (!('__TAURI_INTERNALS__' in window)) return;
    let stale = false;
    void import('@tauri-apps/api/core').then(({invoke}) => {
      if (!stale) return invoke('protect_active_job', { active });
    }).catch(() => {});
    return () => { stale = true; };
  }, [active]);

  return (
    <div
      className="h-screen w-screen flex overflow-hidden select-none"
      style={{ backgroundColor: 'var(--bg-canvas)', color: 'var(--text-primary)' }}
    >
      <Sidebar />

      <div className="flex-1 flex flex-col min-w-0 h-full">
        <MobileHeader onOpenCompute={() => setMobileComputeOpen(true)} />
        <TopHeader />
        {queue.recovery && <div role="status" className="px-5 py-3 text-sm bg-amber-100 text-amber-950">{queue.recovery}</div>}

        <main className="flex-1 overflow-y-auto p-4 pb-24 md:p-6 md:pb-6 select-text">
          {backendMode==='live' && <div hidden={navPage!=='studio'}>
            <WorkspaceModes onActive={setNativeActive}/>
          </div>}
          {backendMode==='live' && (navPage==='studio'||navPage==='gallery') && <ExportRecovery/>}
          {backendMode === 'live' && language && <div hidden={navPage !== 'studio'||pro}>
            <CloudWriter onBusy={setCloudBusy} />
          </div>}
          {navPage === 'studio' && !pro && !language && <StudioPage />}
          {navPage === 'warehouse' && <ModelWarehousePage />}
          {navPage === 'gallery' && <GalleryPage />}
          {navPage === 'deploy' && <DeployLogsPage />}
        </main>
      </div>

      <MobileBottomNav />
      <MobileComputeSheet open={mobileComputeOpen} onClose={() => setMobileComputeOpen(false)} />
      <GpuPickerModal />
      <ManifestVerifyDrawer />
      <OnboardingModal />
      <SettingsModal />
      {accountOpen && <GoogleAccountDialog />}
      {cleanupTarget && <UninstallModal key={JSON.stringify(cleanupTarget)} {...cleanupTarget} />}

      {backendMode === 'live' && colab.state === 'connecting' && !cancellingConnection && (
        <DriveConsentDialog />
      )}

      {toast && !verifyDrawerTarget && (
        <div
          onClick={dismissToast}
          className="fixed bottom-20 left-4 right-4 md:left-auto md:bottom-5 md:right-6 z-50 cursor-pointer rounded-2xl border px-4 py-3 text-[14px] font-semibold shadow-[var(--shadow-md)] md:max-w-[440px]"
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderColor:
              toast.tone === 'ok'
                ? 'var(--ok-border)'
                : toast.tone === 'warn'
                  ? 'var(--warn-border)'
                  : toast.tone === 'danger'
                    ? 'var(--danger-border)'
                    : 'var(--accent-border)',
            color:
              toast.tone === 'ok'
                ? 'var(--ok)'
                : toast.tone === 'warn'
                  ? 'var(--warn)'
                  : toast.tone === 'danger'
                    ? 'var(--danger)'
                    : 'var(--accent)'
          }}
        >
          {toast.text}
        </div>
      )}
    </div>
  );
};

export const App: React.FC = () => (
  <AppProvider>
    <MainShell />
  </AppProvider>
);

export default App;
