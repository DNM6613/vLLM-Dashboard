import { memo, useCallback, useEffect, useMemo, useState } from 'react';
import { Cpu, MemoryStick, HardDrive, CircuitBoard } from 'lucide-react';
import { fmtPct, formatSize } from '../../utils/format';
import { useHardwareStore } from '../../stores/hardware';
import { useI18n } from '../../i18n/context';
import { AnimatedNumber } from '../ui/AnimatedNumber';
import { ProgressBar } from '../ui/ProgressBar';

interface HardwareCardsProps {
  sshConnected: boolean;
}

// Theoretical unidirectional bandwidth per lane (MB/s) by PCIe generation
// (128b/130b encoding) — the 100% reference for the Rx/Tx progress bars.
const PCIE_MBS_PER_LANE: Record<number, number> = { 1: 250, 2: 500, 3: 985, 4: 1969, 5: 3938 };

// Audit 2026-11-04 P-04 (render storm): the WS feed replaces every GPU/cpu/
// memory object on each frame, so memoized cards only hold when they receive
// PRIMITIVE fields — passing the whole GPUInfo object would defeat memo every
// frame. Closure-free formatters live at module level for the same reason.
function pcieMaxMbs(gen: number | null | undefined, width: number | null | undefined): number {
  const perLane = PCIE_MBS_PER_LANE[gen ?? 0] ?? 1969;
  const lanes = width && width > 0 ? width : 8;
  return perLane * lanes;
}

const fmtCpuPct = (v: number) => `${fmtPct(v)}%`;
const fmtUtilPct = (v: number) => `${v.toFixed(0)}%`;
const fmtTempC = (v: number) => `${v.toFixed(0)}°C`;
const fmtMbs = (v: number) => `${v.toFixed(0)} MB/s`;

// Top row (CPU / RAM / DISK / GPU memory): one memoized shell, the parent
// passes primitives + a useCallback-stable formatter.
interface MetricCardProps {
  Icon: typeof Cpu;
  label: string;
  live: boolean;
  value: number;
  format: (v: number) => string;
}

const MetricCard = memo(function MetricCard({ Icon, label, live, value, format }: MetricCardProps) {
  return (
    <div className="bg-bg-card rounded-xl p-4 border border-border shadow-md">
      <div className="flex items-center gap-2 mb-2">
        <Icon className="w-4 h-4 text-accent" />
        <span className="text-sm font-medium">{label}</span>
      </div>
      <div className="text-base font-mono font-bold text-center tabular-nums">
        {live ? <AnimatedNumber value={value} format={format} /> : 'N/A'}
      </div>
    </div>
  );
});

interface GpuCardProps {
  index: number;
  name: string;
  pcieGen: number | null | undefined;
  pcieWidth: number | null | undefined;
  live: boolean;
  utilization: number;
  memUsedMb: number;
  memTotalMb: number;
  powerDrawW: number;
  powerLimitW: number;
  temperatureC: number;
  pcieRxMbs: number | null | undefined;
  pcieTxMbs: number | null | undefined;
}

const GpuCard = memo(function GpuCard({
  index,
  name,
  pcieGen,
  pcieWidth,
  live,
  utilization,
  memUsedMb,
  memTotalMb,
  powerDrawW,
  powerLimitW,
  temperatureC,
  pcieRxMbs,
  pcieTxMbs,
}: GpuCardProps) {
  const { t } = useI18n();
  const maxMbs = pcieMaxMbs(pcieGen, pcieWidth);
  const fmtMemMb = useCallback(
    (v: number) => `${formatSize(v * 1024 * 1024, true)} / ${formatSize(memTotalMb * 1024 * 1024, true)}`,
    [memTotalMb],
  );
  const fmtPowerW = useCallback(
    (v: number) => `${v.toFixed(0)}W / ${powerLimitW}W`,
    [powerLimitW],
  );
  return (
    <div className="bg-bg-card rounded-xl p-4 border border-border shadow-md">
      <div className="mb-2">
        {/* Badge shares only the GPU 0 row (right-aligned); the name
            keeps the full card width below it — otherwise the
            nowrap badge squeezes the flex row and the name wraps
            even when it fits the card width. */}
        <div className="flex items-center justify-between">
          <span className="text-sm font-medium">{t('GPU')} {index}</span>
          {live && pcieGen ? (
            <span className="font-mono text-xs whitespace-nowrap">{`Gen${pcieGen} x${pcieWidth ?? '—'}`}</span>
          ) : null}
        </div>
        <div className="text-xs text-text-muted mt-1">{name}</div>
      </div>
      <div className="space-y-2 text-xs">
        <div className="flex justify-between">
          <span className="text-text-muted">{t('Core')}</span>
          <span className="font-mono">{live ? <AnimatedNumber value={utilization} format={fmtUtilPct} /> : 'N/A'}</span>
        </div>
        <ProgressBar value={live ? utilization : 0} color="bg-success" />
        <div className="flex justify-between">
          <span className="text-text-muted">{t('Memory')}</span>
          <span className="font-mono">{live ? <AnimatedNumber value={memUsedMb} format={fmtMemMb} /> : 'N/A'}</span>
        </div>
        <ProgressBar value={live ? (memUsedMb / Math.max(memTotalMb, 1)) * 100 : 0} color="bg-success" />
        <div className="flex justify-between">
          <span className="text-text-muted">{t('Power')}</span>
          <span className="font-mono">{live ? <AnimatedNumber value={powerDrawW} format={fmtPowerW} /> : 'N/A'}</span>
        </div>
        <ProgressBar value={live ? (powerDrawW / Math.max(powerLimitW, 1)) * 100 : 0} color="bg-warning" />
        <div className="flex justify-between">
          <span className="text-text-muted">{t('Temp')}</span>
          <span className="font-mono">{live ? <AnimatedNumber value={temperatureC} format={fmtTempC} /> : 'N/A'}</span>
        </div>
        <ProgressBar
          value={live ? (temperatureC - 27) / (87 - 27) * 100 : 0}
          color="bg-warning"
        />
        <div className="flex justify-between">
          <span className="text-text-muted">{t('PCIe Rx')}</span>
          <span className="font-mono">{live && pcieRxMbs != null ? <AnimatedNumber value={pcieRxMbs} format={fmtMbs} /> : 'N/A'}</span>
        </div>
        <ProgressBar value={live && pcieRxMbs != null ? (pcieRxMbs / maxMbs) * 100 : 0} />
        <div className="flex justify-between">
          <span className="text-text-muted">{t('PCIe Tx')}</span>
          <span className="font-mono">{live && pcieTxMbs != null ? <AnimatedNumber value={pcieTxMbs} format={fmtMbs} /> : 'N/A'}</span>
        </div>
        <ProgressBar value={live && pcieTxMbs != null ? (pcieTxMbs / maxMbs) * 100 : 0} />
      </div>
    </div>
  );
});

// Bar colors (user ruling 2026-10-21): core / memory green, PCIe Rx/Tx blue
// (default bg-accent), power / temp amber (bg-warning).
export const HardwareCards = memo(function HardwareCards({ sshConnected }: HardwareCardsProps) {
  const gpus = useHardwareStore(s => s.gpus);
  const cpu = useHardwareStore(s => s.cpu);
  const memory = useHardwareStore(s => s.memory);
  const disk = useHardwareStore(s => s.disk);
  const { t } = useI18n();

  const safeGpus = useMemo(() => (Array.isArray(gpus) ? gpus : []), [gpus]);
  const [lastGpus, setLastGpus] = useState<(typeof safeGpus)[number][]>([]);
  useEffect(() => {
    if (safeGpus.length > 0) setLastGpus(safeGpus);
  }, [safeGpus]);
  const displayGpus = safeGpus.length > 0 ? safeGpus : lastGpus;
  const live = sshConnected && safeGpus.length > 0;
  const totalMemoryUsed = safeGpus.reduce((acc, g) => acc + (g.memory_used_mb ?? 0), 0);
  const totalMemory = safeGpus.reduce((acc, g) => acc + (g.memory_total_mb ?? 0), 0);

  // Stable formatter references for the memoized top-row cards: the
  // useCallback deps (totals) change only when the feed actually changes
  // them, so an unchanged value skips the card re-render entirely.
  const memTotal = memory?.total ?? 0;
  const fmtRam = useCallback((v: number) => `${formatSize(v)} / ${formatSize(memTotal)}`, [memTotal]);
  const diskTotal = disk?.total ?? 0;
  const fmtDisk = useCallback((v: number) => `${formatSize(v)} / ${formatSize(diskTotal)}`, [diskTotal]);
  const fmtGpuTotal = useCallback(
    (v: number) => `${formatSize(v * 1024 * 1024, true)} / ${formatSize(totalMemory * 1024 * 1024, true)}`,
    [totalMemory],
  );

  return (
    <>
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
        <MetricCard
          Icon={Cpu}
          label={t('CPU')}
          live={sshConnected && cpu != null}
          value={cpu?.usage ?? 0}
          format={fmtCpuPct}
        />
        <MetricCard
          Icon={MemoryStick}
          label={t('RAM')}
          live={sshConnected && memory != null && memTotal > 0}
          value={memory?.used ?? 0}
          format={fmtRam}
        />
        <MetricCard
          Icon={HardDrive}
          label={t('DISK')}
          live={sshConnected && disk != null && diskTotal > 0}
          value={disk?.used ?? 0}
          format={fmtDisk}
        />
        <MetricCard
          Icon={CircuitBoard}
          label={t('GPU')}
          live={live}
          value={totalMemoryUsed}
          format={fmtGpuTotal}
        />
      </div>

      {displayGpus.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
          {displayGpus.map((gpu) => (
            <GpuCard
              key={gpu.index}
              index={gpu.index}
              name={gpu.name}
              pcieGen={gpu.pcie_gen}
              pcieWidth={gpu.pcie_width}
              live={live}
              utilization={gpu.utilization_gpu ?? 0}
              memUsedMb={gpu.memory_used_mb ?? 0}
              memTotalMb={gpu.memory_total_mb ?? 0}
              powerDrawW={gpu.power_draw_w ?? 0}
              powerLimitW={gpu.power_limit_w ?? 0}
              temperatureC={gpu.temperature_c ?? 0}
              pcieRxMbs={gpu.pcie_rx_mbs}
              pcieTxMbs={gpu.pcie_tx_mbs}
            />
          ))}
        </div>
      )}
    </>
  );
});