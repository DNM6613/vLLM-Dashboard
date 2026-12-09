import { useEffect, useRef, useState } from 'react';
import { errMsgLocalized, useModelStore } from '../stores/model';
import { checkCliTools, downloadModel, getDownloadStatus, getInstallStatus, installCliTool, stopDownload } from '../api/models';
import type { CliStatus } from '../types';
import { useI18n } from '../i18n/context';

interface UseModelDownloadParams {
  defaultSavePath: string;
  onSavePathPersisted: (path: string) => void;
  hfToken: string;
  onSaveHfToken: (value: string) => Promise<void>;
}

export function useModelDownload({ defaultSavePath, onSavePathPersisted, hfToken, onSaveHfToken }: UseModelDownloadParams) {
  const { t } = useI18n();
  const tRef = useRef(t);
  tRef.current = t;
  const { fetchModels, scanModels } = useModelStore();
  const isMountedRef = useRef(true);
  useEffect(() => {
    isMountedRef.current = true;
    return () => { isMountedRef.current = false; };
  }, []);

  const [showDownloadModal, setShowDownloadModal] = useState(false);
  const [downloadModelName, setDownloadModelName] = useState('');
  const [downloadModelSavePath, setDownloadModelSavePath] = useState('');
  const [hfMirror, setHfMirror] = useState(true);
  const [hfTokenDraft, setHfTokenDraft] = useState('');
  // Value the field held when the modal opened — the API masks a stored
  // token as '***', so only an actual edit (value differs from this)
  // triggers a config save; an untouched '***' must not be re-sent.
  const hfTokenInitialRef = useRef('');
  const hfTokenParamRef = useRef(hfToken);
  hfTokenParamRef.current = hfToken;
  const saveHfTokenRef = useRef(onSaveHfToken);
  saveHfTokenRef.current = onSaveHfToken;
  const [downloading, setDownloading] = useState(false);
  const [downloadProgress, setDownloadProgress] = useState(0);
  const [activeDownloadName, setActiveDownloadName] = useState('');
  const [downloadSizeBytes, setDownloadSizeBytes] = useState(0);
  const [downloadTotalSizeBytes, setDownloadTotalSizeBytes] = useState(0);
  const [downloadStalledSecs, setDownloadStalledSecs] = useState<number | null>(null);
  const downloadRepoRef = useRef('');
  const cancelRequestedRef = useRef(false);
  // Synchronous guard (audit 2026-10-20 P3-5): `downloading` is React state,
  // so two clicks in the same frame both read it as false and fire two
  // download requests; the ref closes that window.
  const downloadInFlightRef = useRef(false);
  const [cliStatus, setCliStatus] = useState<CliStatus | null>(null);
  const [checkingCli, setCheckingCli] = useState(false);
  const [installingCli, setInstallingCli] = useState(false);
  const [installMessage, setInstallMessage] = useState('');
  const installPollRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const downloadPollTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Bumped on every modal open/close: an in-flight install-status request
  // that resolves after the modal closed must not re-arm the poll chain.
  const installSessionRef = useRef(0);

  useEffect(() => {
    return () => {
      if (downloadPollTimeoutRef.current) { clearTimeout(downloadPollTimeoutRef.current); downloadPollTimeoutRef.current = null; }
      if (installPollRef.current) { clearTimeout(installPollRef.current); installPollRef.current = null; }
    };
  }, []);

  useEffect(() => {
    installSessionRef.current += 1;
    if (showDownloadModal) {
      if (defaultSavePath) setDownloadModelSavePath((p) => (p ? p : defaultSavePath));
      setHfTokenDraft(hfTokenParamRef.current);
      hfTokenInitialRef.current = hfTokenParamRef.current;
      setCliStatus(null);
      setCheckingCli(true);
      setInstallingCli(false);
      setInstallMessage('');
      checkCliTools()
        .then(status => { if (isMountedRef.current) { setCliStatus(status); setCheckingCli(false); } })
        .catch(() => { if (isMountedRef.current) { setCheckingCli(false); } });
    }
    return () => {
      if (installPollRef.current) { clearTimeout(installPollRef.current); installPollRef.current = null; }
    };
  }, [showDownloadModal, isMountedRef, defaultSavePath]);

  const handleInstallCli = async (tool: 'hf') => {
    setInstallingCli(true);
    setInstallMessage(t('Installing huggingface_hub...'));
    try {
      const result = await installCliTool(tool);
      const logFile = result.log_file;
      let installPollCount = 0;
      const maxInstallPolls = 1200;
      const pollInstall = async () => {
        const session = installSessionRef.current;
        installPollCount++;
        try {
          const status = await getInstallStatus(tool, logFile);
          if (installSessionRef.current !== session) return; // modal closed meanwhile
          if (!isMountedRef.current) return;
          if (status.status === 'installing') {
            setInstallMessage(status.message || tRef.current('Installing...'));
            if (installPollCount < maxInstallPolls) {
              installPollRef.current = setTimeout(pollInstall, 3000);
            } else {
              setInstallingCli(false);
              setInstallMessage(tRef.current('CLI install status polling stopped after 1 hour — the installation may still be running in the background. Check the CLI tools status or backend logs for its real status.'));
            }
          } else if (status.status === 'complete') {
            setInstallingCli(false);
            setInstallMessage('');
            const newStatus = await checkCliTools();
            if (isMountedRef.current) setCliStatus(newStatus);
          } else if (status.status === 'failed') {
            setInstallingCli(false);
            setInstallMessage('');
          } else {
            setInstallingCli(false);
            setInstallMessage('');
          }
        } catch {
          if (isMountedRef.current) {
            setInstallingCli(false);
            setInstallMessage('');
          }
        }
      };
      installPollRef.current = setTimeout(pollInstall, 3000);
    } catch {
      setInstallingCli(false);
      setInstallMessage('');
    }
  };

  const handleDownloadModel = async () => {
    if (downloadInFlightRef.current || downloading) return;
    if (!downloadModelName.trim()) return;
    const repoName = downloadModelName.trim();
    const savePathForDownload = downloadModelSavePath.trim();
    // Audit 2026-10-23 D-5: arm the synchronous guard BEFORE the hf-token
    // save await — two rapid clicks both passed the old guard (it was set
    // only after the save) and the second fired a duplicate download.
    downloadInFlightRef.current = true;
    if (hfTokenDraft !== hfTokenInitialRef.current) {
      try {
        await saveHfTokenRef.current(hfTokenDraft);
        hfTokenInitialRef.current = hfTokenDraft;
      } catch {
        downloadInFlightRef.current = false;
        return;
      }
    }
    try {
      await _startDownload(repoName, savePathForDownload, hfMirror);
    } finally {
      downloadInFlightRef.current = false;
    }
  };

  const _startDownload = async (repoName: string, savePathForDownload: string, hfMirror: boolean) => {
    downloadRepoRef.current = repoName;
    cancelRequestedRef.current = false;
    setDownloading(true);
    setDownloadProgress(0);
    setDownloadSizeBytes(0);
    setDownloadTotalSizeBytes(0);
    setDownloadStalledSecs(null);
    setActiveDownloadName(repoName);
    try {
      const result = await downloadModel(repoName, savePathForDownload, hfMirror);
      // Audit 2026-11-26 F-02: close the modal only AFTER the backend
      // accepted the request. It used to close before the request went
      // out, so a 400 rejection (invalid repo/path) looked like the
      // modal silently dismissing itself.
      setShowDownloadModal(false);
      setDownloadModelName('');
      setDownloadModelSavePath('');
      if (result.model_save_path) onSavePathPersisted(result.model_save_path);
      let pollCount = 0;
      const maxPolls = 1200;
      const logFile = result.log_file;
      const stopPolling = () => {
        setDownloading(false); setDownloadProgress(0); setDownloadStalledSecs(null); setActiveDownloadName(''); fetchModels();
      };
      const pollDownload = async () => {
        pollCount++;
        try {
          const status = await getDownloadStatus(logFile, repoName, savePathForDownload, hfMirror);
          if (!isMountedRef.current) return;
          setDownloadSizeBytes(status.size_bytes ?? 0);
          setDownloadTotalSizeBytes(status.total_size ?? 0);
          if (status.status === 'downloading') {
            setDownloadStalledSecs(null);
            setDownloadProgress(Math.round(status.progress ?? 0));
            if (pollCount < maxPolls) downloadPollTimeoutRef.current = setTimeout(pollDownload, 3000);
            else stopPolling();
          } else if (status.status === 'stalled') {
            setDownloadStalledSecs(status.stalled_secs ?? 0);
            setDownloadProgress(Math.round(status.progress ?? 0));
            if (pollCount < maxPolls) downloadPollTimeoutRef.current = setTimeout(pollDownload, 3000);
            else stopPolling();
          } else if (status.status === 'complete') {
            setDownloadProgress(100); setDownloadStalledSecs(null); setDownloading(false);
            setTimeout(() => { if (isMountedRef.current) { setDownloadProgress(0); setActiveDownloadName(''); } }, 2000);
            scanModels().then(() => fetchModels());
          } else if (status.status === 'failed') {
            setDownloadStalledSecs(null);
            setDownloading(false); setDownloadProgress(0); setActiveDownloadName('');
            fetchModels();
          } else if (status.status === 'stopped') {
            cancelRequestedRef.current = false;
            setDownloadStalledSecs(null);
            setDownloading(false); setDownloadProgress(0); setActiveDownloadName('');
            fetchModels();
          } else {
            setDownloadStalledSecs(null);
            setDownloading(false); setDownloadProgress(0); setActiveDownloadName('');
            fetchModels();
          }
        } catch {
          if (!isMountedRef.current) return;
          if (pollCount < maxPolls) downloadPollTimeoutRef.current = setTimeout(pollDownload, 3000);
          else stopPolling();
        }
      };
      downloadPollTimeoutRef.current = setTimeout(pollDownload, 3000);
    } catch (error) {
      setDownloading(false); setDownloadProgress(0); setActiveDownloadName('');
      // Audit 2026-11-26 F-02: surface the rejection through the ModelList
      // error banner (the model store's error field — same channel
      // useModelManager uses for failed launch-config loads) instead of
      // swallowing it. The modal stays open so the user can retry.
      useModelStore.setState({ error: { kind: 'download', text: errMsgLocalized(error) || tRef.current('Download failed') } });
    }
  };

  const handleCancelDownload = async () => {
    const repo = downloadRepoRef.current;
    if (!repo || cancelRequestedRef.current) return;
    cancelRequestedRef.current = true;
    try {
      await stopDownload(repo);
    } catch {
      cancelRequestedRef.current = false;
    }
  };

  return {
    showDownloadModal,
    setShowDownloadModal,
    downloadModelName,
    setDownloadModelName,
    downloadModelSavePath,
    setDownloadModelSavePath,
    hfMirror,
    setHfMirror,
    hfToken: hfTokenDraft,
    setHfToken: setHfTokenDraft,
    downloading,
    downloadProgress,
    downloadSizeBytes,
    downloadTotalSizeBytes,
    downloadStalledSecs,
    activeDownloadName,
    cliStatus,
    checkingCli,
    installingCli,
    installMessage,
    handleInstallCli,
    handleDownloadModel,
    handleCancelDownload,
  };
}
