import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, Settings, Power, Loader2, Sun, Moon } from 'lucide-react';
import { useI18n } from '../i18n/context';
import { updateServerConfig } from '../api/serverConfig';
import { useTheme } from '../hooks/useTheme';
import { isAuthRequired } from '../stores/auth';
import { invalidateHardwareFetch, invalidateSoftwareFetch, useHardwareStore } from '../stores/hardware';
import { useModelStore } from '../stores/model';
import { useServerConfig } from '../hooks/useServerConfig';
import { useHardwareWebSocket } from '../hooks/useHardwareWebSocket';
import { useModelStatusStore } from '../stores/modelStatus';
import { useConsoleWebSocket } from '../hooks/useConsoleWebSocket';
import { useModelManager } from '../hooks/useModelManager';
import { useModelDownload } from '../hooks/useModelDownload';
import { mergeBenchmarkResults, useBenchmark } from '../hooks/useBenchmark';
import { HardwareCards } from '../components/hardware/HardwareCards';
import { SoftwareVersionBadges } from '../components/hardware/SoftwareVersionBadges';
import { ModelList } from '../components/model/ModelList';
import { ModelStatusCard } from '../components/model/ModelStatusCard';
import { ServerConfigDeployDock } from '../components/modals/ServerConfigDeployDock';
import { DownloadModal } from '../components/modals/DownloadModal';
import { LaunchConfigModal } from '../components/modals/LaunchConfigModal';
import { BenchmarkModal } from '../components/modals/BenchmarkModal';
import { terminalReset } from '../utils/terminalSink';
import { deriveServerOn } from '../utils/powerState';
import { lightColor, lightText } from '../utils/lightStatus';
import { useSettledFlag } from '../hooks/useSettledFlag';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { PowerActionDialog } from '../components/ui/PowerActionDialog';
import { IconButton } from '../components/ui/IconButton';

// After clicking power-on the button keeps spinning for this long (unless
// the server comes up sooner): the backend reports success as soon as the
// machine answers on the network, which is well before the OS is usable, so
// a fixed wait window tells the user to keep waiting.
const POWER_ON_WAIT_MS = 99 * 1000;

// Audit 2026-11-04 P-02: the xterm console was a static import, so the
// ~548 KB terminal chunk (xterm + addons + css) shipped in the entry graph
// and loaded for every first-time visitor. Lazy-loading keeps it out of the
// initial paint; the fallback mirrors the panel shell (same container
// classes) so the layout does not shift when the chunk lands.
const ConsolePanel = lazy(() =>
  import('../components/console/ConsolePanel').then((m) => ({ default: m.ConsolePanel })),
);

function ConsolePanelFallback() {
  const { t } = useI18n();
  return (
    <div
      role="status"
      className="bg-bg-card rounded-xl border border-border overflow-hidden lg:sticky lg:top-4 flex flex-col shadow-md lg:h-[calc(100vh-104px)]"
    >
      <div className="flex-1 min-h-0 h-[50vh] lg:h-auto p-4 bg-[rgb(var(--c-console))] flex items-center justify-center gap-2 text-sm text-text-muted">
        <Loader2 className="w-4 h-4 animate-spin" />
        {t('Loading…')}
      </div>
    </div>
  );
}

export function HomePage() {
  const { t, lang, toggleLang } = useI18n();
  const { theme, toggleTheme } = useTheme();

  const { serverConfig, setServerConfig, savingConfig, configMessage, showServerConfig, setShowServerConfig, sshConnected, sshLight, apiLight, bmcStatus, serverVersion, shuttingDown, shutdownRequested, powerActionError, requestShutdownServer, confirmPowerAction, cancelShutdownServer, powerOning, powerOnError, clearPowerOnError, handlePowerOnServer, handleSaveConfig } = useServerConfig();

  // v6: the three header lights show the NETWORK layer (fresh per-request
  // probe, 2-strike ping debounce owned by the backend); the text is the
  // specific service error. BMC light state is assembled from bmcStatus.
  const bmcLight = {
    net: bmcStatus.net_state ?? 'down',
    code: bmcStatus.error_code ?? null,
    connected: bmcStatus.connected,
    probed: bmcStatus.net_state !== undefined,
  };

  const fetchHardwareMetrics = useHardwareStore(s => s.fetchHardwareMetrics);
  const fetchSoftware = useHardwareStore(s => s.fetchSoftware);
  useHardwareWebSocket();

  const fetchModelStatus = useModelStatusStore(s => s.fetchModelStatus);
  const modelRuntimeStatus = useModelStatusStore(s => s.model);

  useEffect(() => {
    if (sshConnected) return;
    invalidateHardwareFetch();
    invalidateSoftwareFetch();
    useHardwareStore.setState({ gpus: [], cpu: null, memory: null, disk: null, software: null });
  }, [sshConnected]);

  useEffect(() => {
    if (!sshConnected) return;
    fetchSoftware().catch((err) => { console.error('Software info error:', err); });
  }, [sshConnected, fetchSoftware]);

  // Audit 2026-10-23 D-10: subscribe to the fields this page actually
  // renders — the whole-store subscription re-rendered the entire home
  // page on every unrelated store change (an error cleared elsewhere,
  // fetchModels in flight, ...).
  const models = useModelStore(s => s.models);
  const loading = useModelStore(s => s.loading);
  const modelError = useModelStore(s => s.error);
  const clearModelError = useModelStore(s => s.clearError);

  const { benchmarkResults, benchmarkingIds, benchmarkErrors, handleBenchmark, showBenchmarkModal, setShowBenchmarkModal } = useBenchmark();

  const { connectConsole, startConsoleForModel, sendConsoleResize } = useConsoleWebSocket();
  const { refreshing, scanMessage, starting, showLaunchConfigModal, setShowLaunchConfigModal, launchConfigModelName, launchConfigModelPath, launchCommand, setLaunchCommand, launchEnvVars, setLaunchEnvVars, savingLaunchConfig, launchConfigError, handleRefresh, handleStartModel, handleStopModel, handleToggleLock, lockingId, handleOpenLaunchConfig, handleSaveLaunchConfig, handleDeleteModel, deletingId, stoppingId, deleteRequest, confirmDelete, cancelDelete, stopRequest, confirmStop, cancelStop, startRequest, confirmStart, cancelStart } = useModelManager({ startConsoleForModel, sshConnected, connectConsole });
  const saveHfToken = useCallback(async (value: string) => {
    const updated = await updateServerConfig({ hf_token: value.trim() ? value : null });
    setServerConfig(updated);
  }, [setServerConfig]);
  const { showDownloadModal, setShowDownloadModal, downloadModelName, setDownloadModelName, downloadModelSavePath, setDownloadModelSavePath, hfMirror, setHfMirror, hfToken: downloadHfToken, setHfToken: setDownloadHfToken, downloading, downloadProgress, downloadSizeBytes, downloadTotalSizeBytes, downloadStalledSecs, activeDownloadName, cliStatus, checkingCli, installingCli, installMessage, handleInstallCli, handleDownloadModel, handleCancelDownload } = useModelDownload({ defaultSavePath: serverConfig.model_save_path ?? '', onSavePathPersisted: (path: string) => setServerConfig((c) => ({ ...c, model_save_path: path })), hfToken: serverConfig.hf_token ?? '', onSaveHfToken: saveHfToken });

  const [showDeployEnv, setShowDeployEnv] = useState(false);

  // Memoized so the object reference stays stable across re-renders — a
  // fresh literal every render would break ModelList's memo while a
  // download is in flight (audit 2026-10-20 P2-13).
  const downloadProgressInfo = useMemo(
    () => downloading
      ? {
          name: activeDownloadName,
          progress: downloadProgress,
          sizeBytes: downloadSizeBytes,
          totalSizeBytes: downloadTotalSizeBytes,
          stalledSecs: downloadStalledSecs,
        }
      : null,
    [downloading, activeDownloadName, downloadProgress, downloadSizeBytes, downloadTotalSizeBytes, downloadStalledSecs],
  );

  const openDownloadModal = useCallback(() => setShowDownloadModal(true), [setShowDownloadModal]);
  const openBenchmarkModal = useCallback(() => setShowBenchmarkModal(true), [setShowBenchmarkModal]);

  const mergedBenchmarkResults = useMemo(
    () => mergeBenchmarkResults(models, benchmarkResults),
    [models, benchmarkResults],
  );

  const openaiEndpoint = modelRuntimeStatus?.api_port != null && serverConfig.host
    ? `http://${serverConfig.host}:${modelRuntimeStatus.api_port}/v1`
    : null;
  const openaiApiKey = modelRuntimeStatus?.api_key ?? null;

  // Power state is BMC-authoritative when the BMC is actually reporting
  // (powerFresh); a stale 'off' held while the BMC is unreachable must not
  // hide a machine that is actually up and serving, so deriveServerOn
  // falls back to NETWORK-layer reachability otherwise (v6: ping state, not
  // the service layer — a machine that is up but still booting sshd counts
  // as on).
  const serverOn = deriveServerOn(
    bmcStatus,
    sshLight.net !== 'down',   // SSH host answers ICMP (degraded still counts)
    apiLight.net === 'up',     // vLLM API port answers TCP
  );

  const serverOff = !serverOn;
  const powerOffShown = useSettledFlag(serverOff, 2000);

  useEffect(() => {
    if (!powerOffShown) return;
    terminalReset();
  }, [powerOffShown]);

  const [powerOnWaiting, setPowerOnWaiting] = useState(false);
  const powerOnWaitRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearPowerOnWait = useCallback(() => {
    if (powerOnWaitRef.current) {
      clearTimeout(powerOnWaitRef.current);
      powerOnWaitRef.current = null;
    }
  }, []);
  const handlePowerOnClick = useCallback(async () => {
    setPowerOnWaiting(true);
    clearPowerOnWait();
    powerOnWaitRef.current = setTimeout(() => {
      powerOnWaitRef.current = null;
      setPowerOnWaiting(false);
    }, POWER_ON_WAIT_MS);
    try {
      await handlePowerOnServer();
    } catch {
      // Audit 2026-11-04 D-20: the error itself is recorded by the hook
      // (powerOnError) and shown inline in the header; here we only clear
      // the waiting state as before.
      clearPowerOnWait();
      setPowerOnWaiting(false);
    }
  }, [handlePowerOnServer, clearPowerOnWait]);
  useEffect(() => {
    if (serverOn) {
      clearPowerOnWait();
      setPowerOnWaiting(false);
      // A machine that is up makes a stale power-on error obsolete.
      clearPowerOnError();
    }
  }, [serverOn, clearPowerOnWait, clearPowerOnError]);
  useEffect(() => clearPowerOnWait, [clearPowerOnWait]);

  useEffect(() => {
    fetchHardwareMetrics().catch((err) => { console.error('Initial load error:', err); });
  }, [fetchHardwareMetrics]);

  useEffect(() => {
    // Polled over HTTP rather than the hardware WS: the WS frame cadence
    // stalls while deployment probes hold the shared SSH connection lock.
    const poll = () => {
      // Audit 2026-11-04 D-26: while the API-key gate is up every poll
      // would just 401 again — skip the tick.
      if (isAuthRequired()) return;
      fetchModelStatus().catch((err) => { console.error('Model status poll error:', err); });
    };
    void poll();
    const timer = setInterval(poll, 5000);
    return () => clearInterval(timer);
  }, [fetchModelStatus]);

  return (
    <div className="min-h-screen bg-bg mx-auto">
      <div className="sticky top-0 z-40 px-4 md:px-6 py-3 md:py-4 bg-bg/80 backdrop-blur border-b border-border">
        <div className="flex flex-wrap items-center justify-between gap-y-2">
          <div className="flex items-center gap-3">
            <h1 className="text-xl font-bold">vLLM-Dashboard</h1>
            {serverVersion && (
              <span className="px-1.5 py-0.5 rounded bg-bg-hover text-text-muted text-xs font-mono">v{serverVersion}</span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <SoftwareVersionBadges sshConnected={sshConnected} />
            <div className="flex items-center gap-3">
              {/* v6: light color = network layer (fresh probe, 2-strike ping
                  debounce on the backend); text = specific service error.
                  No hover tooltip — the label carries the whole message. */}
              {bmcStatus.configured && (
                <span role="status" className="flex items-center gap-1.5">
                  <span className={`w-2 h-2 rounded-full ${lightColor(bmcLight)}`} />
                  <span className="text-xs text-text-muted">BMC: {lightText(bmcLight, t)}</span>
                </span>
              )}
              <span role="status" className="flex items-center gap-1.5">
                <span className={`w-2 h-2 rounded-full ${lightColor(sshLight)}`} />
                <span className="text-xs text-text-muted">SSH: {lightText(sshLight, t)}</span>
              </span>
              <span role="status" className="flex items-center gap-1.5">
                <span className={`w-2 h-2 rounded-full ${lightColor(apiLight)}`} />
                <span className="text-xs text-text-muted">API: {lightText(apiLight, t)}</span>
              </span>
            </div>
            <div className="flex items-center gap-2">
              <button
                onClick={toggleLang}
                className="px-2 py-1.5 rounded-lg hover:bg-bg-hover transition-colors text-sm font-medium text-text-muted"
                title={lang === 'en' ? '切换到中文' : 'Switch to English'}
              >
                {lang === 'en' ? '中' : 'EN'}
              </button>
              <IconButton
                ariaLabel={theme === 'dark' ? t('Switch to light theme') : t('Switch to dark theme')}
                onClick={toggleTheme}
              >
                {theme === 'dark' ? <Sun className="w-5 h-5" /> : <Moon className="w-5 h-5" />}
              </IconButton>
            </div>
            <span className="w-px h-5 bg-border" aria-hidden="true" />
            <div className="flex items-center gap-2">
              <IconButton
                ariaLabel={t('Server Config')}
                onClick={() => setShowServerConfig(true)}
              >
                <Settings className="w-5 h-5" />
              </IconButton>
              {(serverOn || bmcStatus.configured) && (
                <IconButton
                  ariaLabel={serverOn ? t('Power OFF') : t('Power ON')}
                  onClick={() => (serverOn ? requestShutdownServer() : handlePowerOnClick())}
                  // With a BMC the action rides IPMI — disabled only when the
                  // BMC's own network layer is down. Without one the only
                  // actions are SSH (soft/reboot) — disabled when SSH is down.
                  // A transient degraded ping must not block a power action.
                  disabled={
                    shuttingDown || powerOning || powerOnWaiting ||
                    (bmcStatus.configured ? bmcStatus.net_state === 'down' : !sshConnected)
                  }
                  className={serverOn ? 'text-danger' : 'text-success'}
                >
                  {shuttingDown || powerOning || powerOnWaiting ? <Loader2 className="w-5 h-5 animate-spin" /> : <Power className="w-5 h-5" />}
                </IconButton>
              )}
            </div>
            {/* Audit 2026-11-04 D-19/D-20: failed power actions must not be
                silent. The power-on error is header-only (no dialog there);
                the power-action error also shows inside the still-open
                PowerActionDialog — the header line is the fallback for when
                the user closed that dialog mid-flight. */}
            {powerOnError && (
              <span role="status" className="flex items-center gap-1.5 text-xs text-danger">
                <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                {powerOnError}
              </span>
            )}
            {powerActionError && !shutdownRequested && (
              <span role="status" className="flex items-center gap-1.5 text-xs text-danger">
                <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                {powerActionError}
              </span>
            )}
          </div>
        </div>
      </div>

      <div className="mt-6 px-4 md:px-6 flex flex-col lg:flex-row gap-6">
        <div className="flex-1 min-w-0 space-y-6">
          <HardwareCards sshConnected={sshConnected} />
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 items-start">
            <ModelStatusCard />
            <ModelList
              models={models}
              loading={loading}
              refreshing={refreshing}
              scanMessage={scanMessage}
              error={modelError}
              onClearError={clearModelError}
              starting={starting}
              sshConnected={sshConnected}
              benchmarkResults={mergedBenchmarkResults}
              deletingId={deletingId}
              stoppingId={stoppingId}
              onRefresh={handleRefresh}
              onStart={handleStartModel}
              onStop={handleStopModel}
              onToggleLock={handleToggleLock}
              lockingId={lockingId}
              onOpenLaunchConfig={handleOpenLaunchConfig}
              onDelete={handleDeleteModel}
              onOpenDownload={openDownloadModal}
              onOpenBenchmark={openBenchmarkModal}
              download={downloadProgressInfo}
              onCancelDownload={handleCancelDownload}
              openaiEndpoint={openaiEndpoint}
              openaiApiKey={openaiApiKey}
            />
          </div>
        </div>

        <div className="lg:w-1/2 flex-shrink-0">
          <Suspense fallback={<ConsolePanelFallback />}>
            <ConsolePanel models={models} onSendResize={sendConsoleResize} />
          </Suspense>
        </div>
      </div>

      {(showServerConfig || showDeployEnv) && (
        <ServerConfigDeployDock
          configOpen={showServerConfig}
          deployOpen={showDeployEnv}
          config={serverConfig}
          onConfigChange={setServerConfig}
          onSave={handleSaveConfig}
          saving={savingConfig}
          message={configMessage}
          onOpenDeployEnv={() => setShowDeployEnv(true)}
          onCloseDeployEnv={() => setShowDeployEnv(false)}
          onCloseAll={() => { setShowServerConfig(false); setShowDeployEnv(false); }}
        />
      )}

      {showDownloadModal && (
        <DownloadModal
          modelName={downloadModelName}
          onModelNameChange={setDownloadModelName}
          savePath={downloadModelSavePath}
          onSavePathChange={setDownloadModelSavePath}
          hfMirror={hfMirror}
          onHfMirrorChange={setHfMirror}
          hfToken={downloadHfToken}
          onHfTokenChange={setDownloadHfToken}
          checkingCli={checkingCli}
          cliStatus={cliStatus}
          installingCli={installingCli}
          installMessage={installMessage}
          onInstallCli={handleInstallCli}
          onDownload={handleDownloadModel}
          onClose={() => setShowDownloadModal(false)}
        />
      )}

      {showLaunchConfigModal && (
        <LaunchConfigModal
          modelName={launchConfigModelName}
          modelPath={launchConfigModelPath}
          command={launchCommand}
          onCommandChange={setLaunchCommand}
          envVars={launchEnvVars}
          onEnvVarsChange={setLaunchEnvVars}
          onSave={handleSaveLaunchConfig}
          saving={savingLaunchConfig}
          error={launchConfigError}
          onClose={() => setShowLaunchConfigModal(false)}
        />
      )}

      {showBenchmarkModal && (
        <BenchmarkModal
          models={models}
          benchmarkResults={mergedBenchmarkResults}
          benchmarkingIds={benchmarkingIds}
          benchmarkErrors={benchmarkErrors}
          onBenchmark={handleBenchmark}
          onClose={() => setShowBenchmarkModal(false)}
        />
      )}

      {deleteRequest && (
        <ConfirmDialog
          title={t('Delete {name}?', { name: deleteRequest.name })}
          description={t('The model files on the server will also be deleted.')}
          confirmLabel={t('Delete')}
          danger
          onConfirm={confirmDelete}
          onCancel={cancelDelete}
        />
      )}

      {stopRequest && (
        <ConfirmDialog
          title={t('Stop {name}?', { name: stopRequest.name })}
          description={t('Ongoing inference requests will be interrupted.')}
          confirmLabel={t('Stop')}
          onConfirm={confirmStop}
          onCancel={cancelStop}
        />
      )}

      {startRequest && (
        <ConfirmDialog
          title={t('Start {name}?', { name: startRequest.name })}
          description={t('The running model {name} will be stopped first.', { name: startRequest.stopName })}
          confirmLabel={t('Switch')}
          onConfirm={confirmStart}
          onCancel={cancelStart}
        />
      )}

      {shutdownRequested && (
        <PowerActionDialog
          bmcConfigured={bmcStatus.configured}
          onConfirm={confirmPowerAction}
          onCancel={cancelShutdownServer}
          error={powerActionError}
        />
      )}
    </div>
  );
}
