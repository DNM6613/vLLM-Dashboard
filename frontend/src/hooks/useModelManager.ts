import { useCallback, useEffect, useRef, useState } from 'react';
import { isAuthRequired } from '../stores/auth';
import { errMsgLocalized, invalidateModelFetch, useModelStore } from '../stores/model';
import { useConsoleStore } from '../stores/console';
import { ModelStatus } from '../types';
import { useI18n } from '../i18n/context';

interface UseModelManagerParams {
  startConsoleForModel: (command: string) => void;
  sshConnected: boolean;
  connectConsole: () => void;
}

export function useModelManager({ startConsoleForModel, sshConnected, connectConsole }: UseModelManagerParams) {
  const { t } = useI18n();
  const { fetchModels, syncModelStatus, stopModel, startModel, setModelLock, clearError, scanModels, getLaunchConfig, saveLaunchConfig, deleteModel } = useModelStore();
  const [refreshing, setRefreshing] = useState(false);
  const [scanMessage, setScanMessage] = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  // Audit 2026-10-20 P3-9: the scan-message setTimeout was never cleared,
  // so it could fire after unmount (setState on an unmounted component).
  const isMountedRef = useRef(true);
  const scanMsgTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      if (scanMsgTimerRef.current) { clearTimeout(scanMsgTimerRef.current); scanMsgTimerRef.current = null; }
    };
  }, []);
  const [showLaunchConfigModal, setShowLaunchConfigModal] = useState(false);
  const [launchConfigModelId, setLaunchConfigModelId] = useState('');
  const [launchConfigModelName, setLaunchConfigModelName] = useState('');
  const [launchConfigModelPath, setLaunchConfigModelPath] = useState('');
  const [launchCommand, setLaunchCommand] = useState('');
  const [launchEnvVars, setLaunchEnvVars] = useState('');
  const [savingLaunchConfig, setSavingLaunchConfig] = useState(false);
  // Audit 2026-11-04 D-21: a failed save used to be silent — the user
  // believed the config was stored while the model kept running the old
  // command. Shown through LaunchConfigModal's error prop (modal stays open).
  const [launchConfigError, setLaunchConfigError] = useState<string | null>(null);
  const startingRef = useRef(false);
  const [starting, setStarting] = useState(false);
  const deletingRef = useRef(false);
  const stoppingRef = useRef(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [stoppingId, setStoppingId] = useState<string | null>(null);
  const lockingRef = useRef(false);
  const [lockingId, setLockingId] = useState<string | null>(null);
  const [deleteRequest, setDeleteRequest] = useState<{ modelId: string; name: string } | null>(null);
  const [stopRequest, setStopRequest] = useState<{ modelId: string; name: string } | null>(null);
  const [startRequest, setStartRequest] = useState<{ modelId: string; name: string; stopId: string; stopName: string } | null>(null);

  useEffect(() => {
    if (!sshConnected) return;
    const interval = setInterval(() => {
      // Audit 2026-11-04 D-26: while the API-key gate is up every fetch
      // would just 401 again — skip the tick.
      if (isAuthRequired()) return;
      fetchModels().catch(() => {});
    }, 15000);
    return () => clearInterval(interval);
  }, [sshConnected, fetchModels]);

  useEffect(() => {
    if (!sshConnected) {
      invalidateModelFetch();
      useModelStore.setState({ models: [], loading: false, error: null });
    }
  }, [sshConnected]);

  const chainInFlightRef = useRef(false);
  const runPostConnectChain = useCallback(async () => {
    if (chainInFlightRef.current) {
      if (!useConsoleStore.getState().connected) {
        connectConsole();
      }
      return;
    }
    chainInFlightRef.current = true;
    try {
      useModelStore.setState({ loading: true });
      if (!useConsoleStore.getState().connected) {
        connectConsole();
      }
      let scanResult = await scanModels();
      let retries = 0;
      while (scanResult?.error && retries < 3) {
        await new Promise((r) => setTimeout(r, 10000));
        scanResult = await scanModels();
        retries++;
      }
      await syncModelStatus();
      await fetchModels();
      const current = useModelStore.getState().models;
      if (current.some(m => m.status === ModelStatus.LOADING || m.status === ModelStatus.RUNNING) &&
          !useConsoleStore.getState().connected) {
        connectConsole();
      }
    } finally {
      chainInFlightRef.current = false;
    }
  }, [scanModels, syncModelStatus, fetchModels, connectConsole]);

  const prevSshConnectedRef = useRef(sshConnected);
  useEffect(() => {
    const prev = prevSshConnectedRef.current;
    prevSshConnectedRef.current = sshConnected;
    if (sshConnected && !prev) {
      runPostConnectChain().catch(() => {  });
    }
  }, [sshConnected, runPostConnectChain]);

  useEffect(() => { return () => { clearError(); }; }, [clearError]);

  const handleRefresh = useCallback(async () => {
    setRefreshing(true);
    setScanMessage(null);
    try {
      const scanResult = await scanModels();
      const syncResult = await syncModelStatus();
      await fetchModels();
      const parts: string[] = [];
      let hasError = false;
      if (scanResult && typeof scanResult === 'object' && 'count' in scanResult) {
        if (scanResult.error) { hasError = true; parts.push(t('Scan failed: {error}', { error: scanResult.error })); }
        else {
          parts.push(t('Scanned {count} models', { count: scanResult.count }));
          if (scanResult.removed_stale?.length) parts.push(t('Removed {count} stale model(s)', { count: scanResult.removed_stale.length }));
        }
      }
      if (syncResult && typeof syncResult === 'object' && 'synced' in syncResult) {
        if (syncResult.synced) parts.push(t('Updated {count} statuses', { count: syncResult.synced_count || 0 }));
        else { hasError = true; parts.push(syncResult.error || t('Sync failed')); }
      }
      setScanMessage({ type: hasError ? 'error' : 'success', text: parts.join(' ') || t('Refreshed') });
      if (scanMsgTimerRef.current) clearTimeout(scanMsgTimerRef.current);
      scanMsgTimerRef.current = setTimeout(() => { if (isMountedRef.current) setScanMessage(null); }, hasError ? 5000 : 3000);
    } catch (e: unknown) {
      setScanMessage({ type: 'error', text: errMsgLocalized(e) || t('Refresh failed') });
      if (scanMsgTimerRef.current) clearTimeout(scanMsgTimerRef.current);
      scanMsgTimerRef.current = setTimeout(() => { if (isMountedRef.current) setScanMessage(null); }, 5000);
    } finally { setRefreshing(false); }
  }, [scanModels, syncModelStatus, fetchModels, t]);

  const handleOpenLaunchConfig = useCallback(async (modelId: string, modelName: string, modelPath: string) => {
    setLaunchConfigModelId(modelId);
    setLaunchConfigModelName(modelName);
    setLaunchConfigModelPath(modelPath);
    setLaunchConfigError(null);
    try {
      const result = await getLaunchConfig(modelId);
      setLaunchCommand(result.config?.start_command || '');
      setLaunchEnvVars(result.config?.env_vars || '');
      setShowLaunchConfigModal(true);
    } catch (error: unknown) {
      // Audit 2026-11-04 D-22: a failed load used to be silent — the modal
      // never opened and nothing was shown. Route the error through the
      // existing ModelList banner (fed by the model store's error field).
      useModelStore.setState({ error: { kind: 'launch-config', text: errMsgLocalized(error) || t('Launch config unavailable') } });
    }
  }, [getLaunchConfig, t]);

  const handleSaveLaunchConfig = async () => {
    setSavingLaunchConfig(true);
    setLaunchConfigError(null);
    try {
      await saveLaunchConfig(launchConfigModelId, { start_command: launchCommand, env_vars: launchEnvVars });
      setShowLaunchConfigModal(false);
    } catch (error: unknown) {
      // Audit 2026-11-04 D-21: the failure used to be swallowed — the modal
      // stayed open as if nothing happened. Keep it open and surface the
      // error through the modal's error prop so the user sees the config
      // was NOT saved.
      setLaunchConfigError(t('Save failed: {msg}', { msg: errMsgLocalized(error) || t('unknown error') }));
    } finally { setSavingLaunchConfig(false); }
  };

  const handleDeleteModel = useCallback((modelId: string, modelName: string) => {
    if (deletingRef.current) return;
    setDeleteRequest({ modelId, name: modelName });
  }, []);

  const confirmDelete = useCallback(async () => {
    const req = deleteRequest;
    if (!req) return;
    setDeleteRequest(null);
    deletingRef.current = true;
    setDeletingId(req.modelId);
    try {
      await deleteModel(req.modelId);
      await fetchModels();
    } catch {
    } finally {
      deletingRef.current = false;
      setDeletingId(null);
    }
  }, [deleteRequest, deleteModel, fetchModels]);

  const cancelDelete = useCallback(() => setDeleteRequest(null), []);

  const doStartModel = useCallback(async (modelId: string): Promise<boolean> => {
    if (startingRef.current) return false;
    startingRef.current = true;
    setStarting(true);
    try {
      const startResult = await startModel(modelId);
      const command = startResult.command;
      startConsoleForModel(command);
      await fetchModels();
      return true;
    } catch {
      return false;
    } finally {
      startingRef.current = false;
      setStarting(false);
    }
  }, [startModel, fetchModels, startConsoleForModel]);

  // Starting a second model while another one is running/loading would leave
  // two vLLM processes fighting for the GPU (single current-model platform),
  // so confirm the switch first — the running one is stopped before the start.
  const handleStartModel = useCallback((modelId: string): Promise<boolean> => {
    if (startingRef.current) return Promise.resolve(false);
    const models = useModelStore.getState().models;
    const target = models.find((m) => m.id === modelId);
    const running = models.find((m) => m.status === ModelStatus.RUNNING || m.status === ModelStatus.LOADING);
    if (target && running && running.id !== target.id) {
      setStartRequest({ modelId, name: target.name, stopId: running.id, stopName: running.name });
      return Promise.resolve(false);
    }
    return doStartModel(modelId);
  }, [doStartModel]);

  const handleToggleLock = useCallback(async (modelId: string, locked: boolean): Promise<boolean> => {
    if (lockingRef.current) return false;
    lockingRef.current = true;
    setLockingId(modelId);
    try {
      await setModelLock(modelId, locked);
      await fetchModels();
      return true;
    } catch {
      return false;
    } finally {
      lockingRef.current = false;
      setLockingId(null);
    }
  }, [setModelLock, fetchModels]);

  const doStopModel = useCallback(async (modelId: string): Promise<boolean> => {
    stoppingRef.current = true;
    setStoppingId(modelId);
    useModelStore.setState(state => ({
      models: state.models.map(m => m.id === modelId ? { ...m, status: ModelStatus.STOPPED } : m)
    }));
    let stopped = false;
    try {
      const result = await stopModel(modelId);
      if (!(result && result.stopped === false)) {
        stopped = true;
      }
    } catch {
    } finally {
      stoppingRef.current = false;
      setStoppingId(null);
      fetchModels();
    }
    return stopped;
  }, [stopModel, fetchModels]);

  const handleStopModel = useCallback((modelId: string) => {
    if (stoppingRef.current) return;
    const model = useModelStore.getState().models.find(m => m.id === modelId);
    if (model?.status === ModelStatus.RUNNING) {
      setStopRequest({ modelId, name: model.name });
      return;
    }
    void doStopModel(modelId);
  }, [doStopModel]);

  const confirmStop = useCallback(async () => {
    const req = stopRequest;
    if (!req) return;
    setStopRequest(null);
    await doStopModel(req.modelId);
  }, [stopRequest, doStopModel]);

  const cancelStop = useCallback(() => setStopRequest(null), []);

  // Switch flow: stop the running model first and only start the target once
  // the stop confirmed — a second vLLM process must not start while the first
  // may still hold the GPU (single current-model platform).
  const confirmStart = useCallback(async () => {
    const req = startRequest;
    if (!req) return;
    setStartRequest(null);
    const stopped = await doStopModel(req.stopId);
    if (stopped) {
      await doStartModel(req.modelId);
    } else {
      // Audit 2026-11-04 D-23: the stop failed — the start must not be
      // skipped silently (the dialog is already closed). Say so through the
      // existing ModelList banner.
      useModelStore.setState({
        error: { kind: 'start', text: t('{name} could not be stopped', { name: req.stopName }) },
      });
    }
  }, [startRequest, doStopModel, doStartModel, t]);

  const cancelStart = useCallback(() => setStartRequest(null), []);

  return {
    refreshing,
    scanMessage,
    starting,
    showLaunchConfigModal,
    setShowLaunchConfigModal,
    launchConfigModelName,
    launchConfigModelPath,
    launchCommand,
    setLaunchCommand,
    launchEnvVars,
    setLaunchEnvVars,
    savingLaunchConfig,
    launchConfigError,
    handleRefresh,
    handleStartModel,
    handleStopModel,
    handleToggleLock,
    lockingId,
    handleOpenLaunchConfig,
    handleSaveLaunchConfig,
    handleDeleteModel,
    deletingId,
    stoppingId,
    deleteRequest,
    confirmDelete,
    cancelDelete,
    stopRequest,
    confirmStop,
    cancelStop,
    startRequest,
    confirmStart,
    cancelStart,
  };
}
