export interface Provider { id: string; label: string; available: boolean; models?: string[]; }

export const DEFAULT_PROVIDERS: Provider[] = [
  { id: 'fake', label: 'Fake (offline)', available: true, models: ['fake-v1'] },
  { id: 'openai', label: 'OpenAI', available: false, models: ['gpt-5.4-mini', 'gpt-4o-mini'] },
  { id: 'gemini', label: 'Google Gemini', available: false, models: ['gemini-2.5-flash-lite', 'gemini-2.5-flash', 'gemini-1.5-pro'] },
];

export function mergeProviders(providers: Provider[]): Provider[] {
  const byId = new Map(DEFAULT_PROVIDERS.map(p => [p.id, p]));
  providers.forEach(p => byId.set(p.id, { ...byId.get(p.id), ...p, models: p.models?.length ? p.models : byId.get(p.id)?.models }));
  return [...byId.values()];
}

export function ProviderModelFields({
  providers,
  provider,
  modelId,
  onProvider,
  onModel,
}: {
  providers: Provider[];
  provider: string;
  modelId: string;
  onProvider: (provider: string) => void;
  onModel: (modelId: string) => void;
}) {
  const options = mergeProviders(providers);
  const selected = options.find(p => p.id === provider) ?? options[0];
  return (
    <div className="form-row">
      <label className="drawer-field">
        <span>Provider</span>
        <select value={provider} onChange={e => { onProvider(e.target.value); onModel(''); }}>
          {options.map(p => (
            <option key={p.id} value={p.id}>{p.label}{p.available ? '' : ' (key not detected)'}</option>
          ))}
        </select>
      </label>
      <label className="drawer-field">
        <span>Model <small>(blank = provider default)</small></span>
        <select value={modelId} onChange={e => onModel(e.target.value)}>
          <option value="">Default ({selected?.models?.[0] ?? 'provider default'})</option>
          {(selected?.models ?? []).map(m => <option key={m} value={m}>{m}</option>)}
        </select>
      </label>
    </div>
  );
}
