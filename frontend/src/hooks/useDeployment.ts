import { useCallback, useEffect, useRef, useState } from 'react';
import { isAuthRequired } from '../stores/auth';
import { tRaw } from '../i18n/strings';
import {
  apiErrorMessage,
  applyCuda,
  applyDriver,
  applyVllm,
  getCudaInfo,
  getDeployState,
  getDrivers,
  getPreflight,
  getVllmInfo,
  rebootServer,
  updateDeployState,
  type CudaInfo,
  type DeployState,
  type DriverList,
  type Preflight,
  type VllmApplyPayload,
  type VllmInfo,
} from '../api/deployment';

export function useDeployment(open: boolean) {
  const [preflight, setPreflight] = useState<Preflight | null>(null);
  const [preflightLoading, setPreflightLoading] = useState(false);
  // Becomes true once the first loadAll settles (success or partial). The
  // Re-check button must not flash on the first render before the mount-time
  // effect kicks off loadAll — preflightLoading alone starts false, so the
  // button would appear for a frame on page open.
  const [hasLoaded, setHasLoaded] = useState(false);
  const [drivers, setDrivers] = useState<DriverList | null>(null);
  const [cuda, setCuda] = useState<CudaInfo | null>(null);
  const [vllm, setVllm] = useState<VllmInfo | null>(null);
  const [state, setState] = useState<DeployState | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  // In-flight guard: a stalled probe (the AI server's sshd occasionally
  // holds a channel open for tens of seconds) must not pile up behind every
  // 5s tick — overlapping probes on one pooled connection were amplifying
  // the AI server's load exactly when it was slow.
  // Audit 2026-11-04 D-24: loadAll (open-time load + Re-check) now shares
  // this guard, so a Re-check can never overlap an in-flight round — two
  // overlapping rounds would fire 10 concurrent SSH probes.
  const pollInFlight = useRef(false);

  // Each probe settles independently: the AI server's sshd intermittently
  // stalls for tens of seconds, and one slow probe must not blank the whole
  // modal — the old Promise.all rendered "nothing at all" whenever any
  // single endpoint timed out. Successful probes render immediately; the
  // failures become a partial-load notice with a retry via Re-check.
  const loadAll = useCallback(async () => {
    // Audit 2026-11-04 D-24: respect the pollInFlight guard (the 5s poll
    // sets it too). A Re-check while a round is still in flight would
    // overlap 10 concurrent SSH probes — instead of firing immediately,
    // wait for the in-flight round to settle. Skipping would silently drop
    // the user's Re-check; the wait is bounded because every probe carries
    // the axios timeout.
    while (pollInFlight.current) {
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    pollInFlight.current = true;
    try {
      setPreflightLoading(true);
      const failures: string[] = [];
      const track = async <T>(set: (v: T) => void, fn: () => Promise<T>, key: string) => {
        try {
          set(await fn());
        } catch {
          failures.push(key);
        }
      };
      await Promise.all([
        track(setPreflight, getPreflight, 'preflight'),
        track(setDrivers, getDrivers, 'drivers'),
        track(setState, getDeployState, 'state'),
        track(setCuda, getCudaInfo, 'cuda'),
        track(setVllm, getVllmInfo, 'vllm'),
      ]);
      setPreflightLoading(false);
      setHasLoaded(true);
      if (failures.length === 0) {
        setError('');
      } else {
        setError(
          tRaw('Partial load failed ({n} of 5) — retry with Re-check.')
            .replace('{n}', String(failures.length)),
        );
      }
    } finally {
      pollInFlight.current = false;
    }
  }, []);

  useEffect(() => {
    if (open) {
      loadAll();
    }
  }, [open, loadAll]);

  const refreshDrivers = useCallback(async () => {
    try {
      setDrivers(await getDrivers());
    } catch {
      // keep the previous snapshot
    }
  }, []);

  const refreshState = useCallback(async () => {
    try {
      setState(await getDeployState());
    } catch {
      // keep the previous snapshot
    }
  }, []);

  const refreshCuda = useCallback(async () => {
    try {
      setCuda(await getCudaInfo());
    } catch {
      // keep the previous snapshot
    }
  }, []);

  const refreshVllm = useCallback(async () => {
    try {
      setVllm(await getVllmInfo());
    } catch {
      // keep the previous snapshot
    }
  }, []);

  const refreshPreflight = useCallback(async () => {
    try {
      setPreflight(await getPreflight());
    } catch {
      // keep the previous snapshot
    }
  }, []);

  // Light polling while the modal is open: driver reconciliation (post-reboot
  // verification) + task-driven state changes surface without manual refresh.
  useEffect(() => {
    if (!open) return;
    const timer = setInterval(() => {
      // Audit 2026-11-04 D-26: while the API-key gate is up every probe
      // would just 401 again — skip the tick.
      if (isAuthRequired()) return;
      if (pollInFlight.current) return;
      pollInFlight.current = true;
      Promise.all([
        refreshPreflight(),
        refreshDrivers(),
        refreshState(),
        refreshCuda(),
        refreshVllm(),
      ]).finally(() => {
        pollInFlight.current = false;
      });
    }, 5000);
    return () => clearInterval(timer);
  }, [open, refreshPreflight, refreshDrivers, refreshState, refreshCuda, refreshVllm]);

  const runAction = useCallback(async (fn: () => Promise<unknown>): Promise<boolean> => {
    setBusy(true);
    setError('');
    try {
      await fn();
      await refreshDrivers();
      await refreshState();
      return true;
    } catch (e) {
      setError(apiErrorMessage(e));
      return false;
    } finally {
      setBusy(false);
    }
  }, [refreshDrivers, refreshState]);

  const handleApplyDriver = useCallback((pkg: string) => runAction(
    () => applyDriver(pkg),
  ), [runAction]);

  const handleReboot = useCallback(() => runAction(() => rebootServer()), [runAction]);

  const handleCuda = useCallback((version: string, installSystem: boolean) =>
    runAction(async () => {
      const result = await applyCuda(version, installSystem);
      // Pull the freshly created task (with its log tail) into the tab
      // immediately; runAction's refreshState covers the global banner.
      if (result.task_id) setCuda(await getCudaInfo());
    }), [runAction]);

  const handleVllm = useCallback((payload: VllmApplyPayload) => runAction(
    async () => {
      await applyVllm(payload);
      // Pull the freshly created task (with its log tail) into the tab
      // immediately — the tab panel must not wait for the next 5s poll.
      await refreshVllm();
    },
  ), [runAction, refreshVllm]);

  const handleMirrors = useCallback(async (mirrors: { pypi?: string }) => {
    try {
      setState(await updateDeployState({ mirrors }));
      setError('');
      return true;
    } catch (e) {
      setError(apiErrorMessage(e));
      return false;
    }
  }, []);

  return {
    preflight,
    preflightLoading,
    hasLoaded,
    drivers,
    cuda,
    vllm,
    state,
    error,
    busy,
    loadAll,
    refreshDrivers,
    refreshCuda,
    refreshVllm,
    handleApplyDriver,
    handleReboot,
    handleCuda,
    handleVllm,
    handleMirrors,
  };
}

export type UseDeployment = ReturnType<typeof useDeployment>;
