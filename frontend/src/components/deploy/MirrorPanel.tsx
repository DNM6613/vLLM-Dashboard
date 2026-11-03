import { useState } from 'react';
import { Globe } from 'lucide-react';
import { useI18n } from '../../i18n/context';

interface MirrorPanelProps {
  pypi: string;
  saving: boolean;
  onSave: (mirrors: { pypi?: string }) => Promise<boolean>;
}

const PYPI_PRESETS = [
  { value: '', label: 'pypi.org (official)' },
  { value: 'https://pypi.tuna.tsinghua.edu.cn/simple/', label: 'Tsinghua' },
  { value: 'https://mirrors.aliyun.com/pypi/simple/', label: 'Aliyun' },
];

export function MirrorPanel({ pypi, saving, onSave }: MirrorPanelProps) {
  const { t } = useI18n();
  const [pypiPick, setPypiPick] = useState(PYPI_PRESETS.some((p) => p.value === pypi) ? pypi : 'custom');
  const [pypiCustom, setPypiCustom] = useState(PYPI_PRESETS.some((p) => p.value === pypi) ? '' : pypi);
  const [busy, setBusy] = useState(false);

  // Selection IS the commit: no separate save button. Preset picks save
  // immediately; a custom URL saves when the input is committed (blur or
  // Enter) so half-typed URLs are never persisted.
  const save = async (value: string) => {
    setBusy(true);
    await onSave({ pypi: value });
    setBusy(false);
  };

  const handlePick = (value: string) => {
    setPypiPick(value);
    if (value !== 'custom') void save(value);
  };

  const commitCustom = () => {
    if (pypiPick === 'custom') void save(pypiCustom.trim());
  };

  return (
    <section className="border border-border rounded-lg px-4 py-3 flex items-center gap-3 flex-wrap">
      <span className="flex items-center gap-2 text-sm font-medium shrink-0">
        <Globe className="w-4 h-4 text-accent" />
        {t('Mirror sources')}
      </span>
      <select
        id="mirror-pypi"
        value={pypiPick}
        onChange={(e) => handlePick(e.target.value)}
        disabled={busy || saving}
        className="px-3 py-1.5 bg-bg rounded-lg border border-border text-text focus:border-accent focus:outline-none text-sm !font-sans"
      >
        {PYPI_PRESETS.map((p) => <option key={p.value} value={p.value}>{t(p.label)}</option>)}
        <option value="custom">{t('Custom')}</option>
      </select>
      {pypiPick === 'custom' && (
        <input
          type="text"
          value={pypiCustom}
          onChange={(e) => setPypiCustom(e.target.value)}
          onBlur={commitCustom}
          onKeyDown={(e) => { if (e.key === 'Enter') commitCustom(); }}
          placeholder="https://mirror.example.com/pypi/simple/"
          autoFocus
          className="px-3 py-1.5 bg-bg rounded-lg border border-border text-text focus:border-accent focus:outline-none font-mono text-sm flex-1 min-w-[240px]"
        />
      )}
    </section>
  );
}
