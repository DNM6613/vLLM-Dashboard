import { useEffect, useState } from 'react';
import {
  Box, Rocket, Wrench,
} from 'lucide-react';
import { useI18n } from '../../i18n/context';
import { Modal } from '../ui/Modal';
import { useDeployment } from '../../hooks/useDeployment';
import { DriverTab } from '../deploy/DriverTab';
import { CudaTab } from '../deploy/CudaTab';
import { VllmTab } from '../deploy/VllmTab';
import { isFreshFinished, taskActive, TaskPanel } from '../deploy/TaskPanel';

type TabId = 'driver' | 'cuda' | 'vllm';

/**
 * Dialog body of the environment-deployment panel. Rendered either inside
 * the standalone Modal (DeployEnvModal) or the docked right slot
 * (ServerConfigDeployDock), which owns the header row. The hooks here poll
 * the server every 5s, so the slot keeps this unmounted while collapsed.
 */
export function DeployEnvPanel() {
  const { t } = useI18n();
  const dep = useDeployment(true);
  const [activeTab, setActiveTab] = useState<TabId>('driver');
  const [driverPick, setDriverPick] = useState('');
  const [cudaPick, setCudaPick] = useState('');
  // Matches the backend default (system CUDA Toolkit = robust default; see
  // _default_state). The effect below resyncs from persisted state on load.
  const [cudaInstallSystem, setCudaInstallSystem] = useState(true);

  // Keep local tab selections in sync with persisted state (initial load).
  // Local radio clicks do not write state, so this does not fight the
  // user's in-progress selection.
  const selDriver = dep.state?.selected.driver ?? '';
  const selCuda = dep.state?.selected.cuda ?? '';
  useEffect(() => { if (selDriver) setDriverPick(selDriver); }, [selDriver]);
  useEffect(() => { if (selCuda) setCudaPick(selCuda); }, [selCuda]);
  // Key the effect on the exact values it reads (not dep.state object
  // identity, which changes on every load) — keeps exhaustive-deps happy
  // without re-running on unrelated state refreshes.
  const hasState = Boolean(dep.state);
  const persistedCudaInstallSystem = dep.state?.selected.cuda_install_system;
  useEffect(() => {
    if (hasState) setCudaInstallSystem(Boolean(persistedCudaInstallSystem));
  }, [hasState, persistedCudaInstallSystem]);

  const cudaLocked = Boolean(dep.state?.locks.cuda);

  const TABS: { id: TabId; label: string; locked: boolean }[] = [
    { id: 'driver', label: t('GPU Driver'), locked: false },
    { id: 'cuda', label: 'CUDA', locked: cudaLocked },
    { id: 'vllm', label: 'vLLM', locked: false },
  ];

  // The ONE task progress card of this modal: the newest deployment task of
  // any kind, always rendered at the very top — above the tab bar — so it
  // stays in the same spot with the same title no matter which tab is open
  // (user ruling 2026-11-04: one shared window, one progress card).
  const stateTask = dep.state?.active_task ?? null;
  const showTask = stateTask && stateTask.status !== 'awaiting_reboot' &&
    (taskActive(stateTask) || isFreshFinished(stateTask));
  // One shared card, one heading: "任务进度" for every task kind — the
  // running task's own step list shows what is being installed. Driver
  // tasks keep the package name suffix (which package matters there).
  const taskTitle = !stateTask
    ? ''
    : `${t('Task progress')}${stateTask.kind === 'driver' && stateTask.result?.package ? ` · ${stateTask.result.package}` : ''}`;

  return (
    <div className="space-y-4">
      {dep.error && (
        <div className="border border-danger/40 bg-danger/10 rounded-lg p-3 text-xs text-danger">{dep.error}</div>
      )}

      {showTask && stateTask && (
        <TaskPanel
          task={stateTask}
          title={taskTitle}
          successText={stateTask.kind === 'driver' && stateTask.result?.package
            ? t('Driver {pkg} installed and verified.', { pkg: String(stateTask.result.package) })
            : undefined}
        />
      )}

      {/* tabs */}
      <div className="flex gap-1 border-b border-border">
        {TABS.map((tab) => (
          <button
            key={tab.id}
            onClick={() => setActiveTab(tab.id)}
            className={`flex items-center gap-1.5 px-4 py-2 text-sm rounded-t-lg border border-b-0 transition-colors ${
              activeTab === tab.id
                ? 'border-border bg-bg-card text-text'
                : 'border-transparent text-text-muted hover:text-text'
            }`}
          >
            {tab.id === 'driver' ? <Box className="w-3.5 h-3.5" /> : tab.id === 'cuda' ? <CpuIcon /> : <Wrench className="w-3.5 h-3.5" />}
            {tab.label}
            {tab.locked && <span className="text-[10px] text-warning">{t('locked')}</span>}
          </button>
        ))}
      </div>

      {activeTab === 'driver' && (
        <DriverTab
          data={dep.drivers}
          picked={driverPick}
          onPick={setDriverPick}
          onApply={dep.handleApplyDriver}
          onReboot={dep.handleReboot}
          busy={dep.busy}
        />
      )}
      {activeTab === 'cuda' && (
        <CudaTab
          locked={cudaLocked}
          info={dep.cuda}
          pickedVersion={cudaPick}
          onPickVersion={setCudaPick}
          installSystem={cudaInstallSystem}
          onApply={dep.handleCuda}
          busy={dep.busy}
        />
      )}
      {activeTab === 'vllm' && (
        <VllmTab
          info={dep.vllm}
          cudaVersion={cudaInstallSystem ? (cudaPick || (dep.state?.selected.cuda ?? '')) : ''}
          cudaInstallSystem={cudaInstallSystem}
          currentToolkit={dep.cuda?.current_toolkit ?? ''}
          pypiMirror={dep.state?.mirrors.pypi ?? ''}
          onSaveMirror={dep.handleMirrors}
          onApply={dep.handleVllm}
          busy={dep.busy}
        />
      )}
    </div>
  );
}

interface DeployEnvModalProps {
  onClose: () => void;
}

export function DeployEnvModal({ onClose }: DeployEnvModalProps) {
  const { t } = useI18n();
  return (
    <Modal title={t('Environment Deployment')} icon={<Rocket className="w-5 h-5" />} maxWidth="max-w-4xl" hideScrollbar backdrop={false} onClose={onClose}
    >
      <DeployEnvPanel />
    </Modal>
  );
}

// Small inline CPU icon to avoid an extra lucide import name clash.
function CpuIcon() {
  return (
    <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="4" y="4" width="16" height="16" rx="2" />
      <rect x="9" y="9" width="6" height="6" />
      <path d="M9 1v3M15 1v3M9 20v3M15 20v3M1 9h3M1 15h3M20 9h3M20 15h3" />
    </svg>
  );
}
