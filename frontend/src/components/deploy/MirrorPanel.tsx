import { useState } from 'react';
import { Globe } from 'lucide-react';
import { useI18n } from '../../i18n/context';
import { Button } from '../ui/Button';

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

const FIELD_CLASS = 'px-3 py-1.5 bg-bg rounded-lg border border-border text-text focus:border-accent focus:outline-none font-mono text-sm';

export function MirrorPanel({ pypi, saving, onSave }: MirrorPanelProps) {
  const { t } = useI18n();
  const [pypiPick, setPypiPick] = useState(PYPI_PRESETS.some((p) => p.value === pypi) ? pypi : 'custom');
  const [pypiCustom, setPypiCustom] = useState(PYPI_PRESETS.some((p) => p.value === pypi) ? '' : pypi);
  const [busy, setBusy] = useState(false);

  const effPypi = pypiPick === 'custom' ? pypiCustom.trim() : pypiPick;

  const handleSave = async () => {
    setBusy(true);
    await onSave({ pypi: effPypi });
    setBusy(false);
  };

  return (
    <section className="border border-border rounded-lg p-4">
      <div className="flex items-center gap-2 mb-3">
        <Globe className="w-4 h-4 text-accent" />
        <h4 className="text-sm font-medium">{t('Mirror sources')}</h4>
        <span className="text-[11px] text-text-muted font-normal">
          {PYPI_PRESETS.find((p) => p.value === pypi)?.label ?? (pypi ? t('custom') : t('official'))}
        </span>
      </div>
      <div className="text-xs text-text-muted mb-3">
        {t('Applied to vLLM / torch installs to avoid download timeouts.')}
      </div>
      <div>
        <label className="block text-xs text-text-muted mb-1" htmlFor="mirror-pypi">
          PyPI
        </label>
        <div className="flex gap-2">
          <select
            id="mirror-pypi"
            value={pypiPick}
            onChange={(e) => setPypiPick(e.target.value)}
            className={`${FIELD_CLASS} flex-1 !font-sans`}
          >
            {PYPI_PRESETS.map((p) => <option key={p.value} value={p.value}>{t(p.label)}</option>)}
            <option value="custom">{t('Custom')}</option>
          </select>
          {pypiPick === 'custom' && (
            <input
              type="text"
              value={pypiCustom}
              onChange={(e) => setPypiCustom(e.target.value)}
              placeholder="https://mirror.example.com/pypi/simple/"
              className={`${FIELD_CLASS} flex-1`}
            />
          )}
        </div>
      </div>
      <div className="flex justify-end mt-3">
        <Button size="sm" variant="primary" onClick={handleSave} disabled={busy || saving}>
          {t('Save')}
        </Button>
      </div>
    </section>
  );
}
