import { useEffect, useState } from 'react';
import { botApiRequest } from '../../data/operatorApi';
import AiLabBoard from './AiLabBoard';
import { DEFAULT_PROVIDERS, type Provider } from './providers';

export default function BoardPage({ onOpenRun }: { onOpenRun: (runId: string) => void }) {
  const [providers, setProviders] = useState<Provider[]>(DEFAULT_PROVIDERS);

  useEffect(() => {
    botApiRequest('/providers', { cache: 'no-store' })
      .then(response => response.ok ? response.json() as Promise<{ providers: Provider[] }> : null)
      .then(body => { if (body) setProviders(body.providers); })
      .catch(() => {});
  }, []);

  return (
    <main className="fleet-page">
      <AiLabBoard providers={providers} onOpenRun={onOpenRun}/>
    </main>
  );
}
