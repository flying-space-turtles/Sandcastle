import { useEffect, useState, type ReactNode } from 'react';
import { KeyRound, Trophy } from 'lucide-react';
import { botApiRequest, getOperatorToken } from '../data/operatorApi';

type GateState = 'checking' | 'ready' | 'missing' | 'rejected';

const MESSAGES: Record<'missing' | 'rejected', string> = {
  missing: 'Enter the operator token in Match controls before using AI Lab, Board or Runs.',
  rejected: 'The operator token was rejected. Enter the correct token in Match controls.',
};

/**
 * Shows operator-only pages (AI Lab, Board, Runs) only when an accepted
 * operator token is present; otherwise the whole page is a prompt to enter it.
 */
export default function OperatorGate({ children, onOpenMatch }: { children: ReactNode; onOpenMatch: () => void }) {
  const [state, setState] = useState<GateState>(() => getOperatorToken() ? 'checking' : 'missing');

  useEffect(() => {
    if (state !== 'checking') return;
    let cancelled = false;
    botApiRequest('/catalog', { cache: 'no-store' })
      .then(response => { if (!cancelled) setState(response.status === 401 ? 'rejected' : 'ready'); })
      // An unreachable controller is not a token problem: let the page show its own error.
      .catch(() => { if (!cancelled) setState('ready'); });
    return () => { cancelled = true; };
  }, [state]);

  if (state === 'ready') return <>{children}</>;

  return (
    <main className="fleet-page">
      {state === 'checking'
        ? (
          <div className="operator-gate" role="status" aria-busy="true">
            <span className="ai-board__spinner" aria-hidden/>
            <p>Checking operator token…</p>
          </div>
        )
        : (
          <div className="operator-gate" role="alert">
            <KeyRound size={28}/>
            <h2>Operator token required</h2>
            <p>{MESSAGES[state]}</p>
            <button className="primary-button" onClick={onOpenMatch}><Trophy size={15}/>Open Match controls</button>
          </div>
        )}
    </main>
  );
}
