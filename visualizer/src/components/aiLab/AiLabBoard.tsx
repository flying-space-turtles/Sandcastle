import { useCallback, useEffect, useState, type DragEvent } from 'react';
import { Bot, Brain, ExternalLink, FlaskConical, Lock, Plus, Rocket, User, X } from 'lucide-react';
import { gameserverApiUrl } from '../../data/arenaConfig';
import { OperatorAuthError, botApiRequest, getOperatorToken } from '../../data/operatorApi';
import {
  appLabel,
  assignmentRequest,
  isDeployableApp,
  isLiveMatch,
  parseDragItem,
  playerIdForAssignment,
  playerOptions,
  type BoardAssignment,
  type BoardChallenge,
  type DragItem,
  type PlayerOption,
} from './boardModel';
import { ProviderModelFields, type Provider } from './providers';

interface MatchPlan {
  assignments: BoardAssignment[];
  selected_challenge: BoardChallenge | null;
  deployed_challenge: BoardChallenge | null;
}

interface ChallengeOption { id: string; label: string; }

interface TeamStatus { id: number; running: boolean; deployment_id: string | null; }

const DRAG_MIME = 'application/x-sandcastle-board';
const POLL_MS = 5000;

async function botApi<T>(path: string, body?: unknown): Promise<T> {
  const response = await botApiRequest(path, body === undefined ? { cache: 'no-store' } : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const payload = await response.json().catch(() => ({})) as T & { error?: string; output?: string };
  if (response.status === 401 || response.status === 403) {
    throw new OperatorAuthError('The operator token was rejected. Enter the correct token in Match controls.');
  }
  if (!response.ok) {
    const detail = payload.error || payload.output || `HTTP ${response.status}`;
    throw new Error(detail.length > 600 ? `${detail.slice(0, 600)}...` : detail);
  }
  return payload;
}

const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);

function PlayerIcon({ kind }: { kind: PlayerOption['kind'] }) {
  if (kind === 'human') return <User size={15}/>;
  if (kind === 'scripted') return <Bot size={15}/>;
  return <Brain size={15}/>;
}

// ── Library card (draggable source) ──────────────────────────────────────────

function LibraryCard({
  item, title, detail, icon, disabled, picked, onPick, onDragState,
}: {
  item: DragItem;
  title: string;
  detail: string;
  icon: JSX.Element;
  disabled: boolean;
  picked: boolean;
  onPick: (item: DragItem | null) => void;
  onDragState: (item: DragItem | null) => void;
}) {
  function onDragStart(event: DragEvent<HTMLButtonElement>) {
    event.dataTransfer.setData(DRAG_MIME, JSON.stringify(item));
    event.dataTransfer.effectAllowed = 'copy';
    onDragState(item);
  }
  return (
    <button
      type="button"
      className={`ai-board-card ${picked ? 'is-picked' : ''}`}
      draggable={!disabled}
      disabled={disabled}
      aria-pressed={picked}
      onDragStart={onDragStart}
      onDragEnd={() => onDragState(null)}
      onClick={() => onPick(picked ? null : item)}
      title={disabled ? detail : 'Drag onto a slot, or click and then click a slot'}
    >
      <span className="ai-board-card__icon">{icon}</span>
      <span className="ai-board-card__text"><strong>{title}</strong><small>{detail}</small></span>
    </button>
  );
}

// ── Slot (drop target) ───────────────────────────────────────────────────────

function Slot({
  label, accepts, value, placeholder, icon, locked, busy, pending, onDropItem, onClear, extra,
}: {
  label: string;
  accepts: DragItem['kind'];
  value: string | null;
  placeholder: string;
  icon: JSX.Element;
  locked: boolean;
  busy: boolean;
  /** The card being dragged or picked, if any. */
  pending: DragItem | null;
  onDropItem: (item: DragItem) => void;
  onClear?: () => void;
  /** Shown after the slot, e.g. a link to the team's running bot. */
  extra?: JSX.Element | null;
}) {
  const [over, setOver] = useState(false);
  const interactive = !locked && !busy;
  const active = pending?.kind === accepts;

  function onDragOver(event: DragEvent<HTMLDivElement>) {
    if (!interactive || !active) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    setOver(true);
  }

  function onDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setOver(false);
    const item = parseDragItem(event.dataTransfer.getData(DRAG_MIME));
    if (interactive && item?.kind === accepts) onDropItem(item);
  }

  return (
    <div className="ai-board-row">
      <span className="ai-board-row__label">{label}</span>
      <div
        className={`ai-board-slot ${value ? 'is-filled' : ''} ${active && interactive ? 'is-target' : ''} ${over ? 'is-over' : ''} ${busy ? 'is-busy' : ''}`}
        onDragOver={onDragOver}
        onDragLeave={() => setOver(false)}
        onDrop={onDrop}
      >
        <button
          type="button"
          className="ai-board-slot__body"
          disabled={!interactive || !active}
          onClick={() => { if (pending && active) onDropItem(pending); }}
          aria-label={`${label}: ${value || placeholder}${active ? '. Activate to place the picked card here.' : ''}`}
        >
          <span className="ai-board-card__icon">{icon}</span>
          <span className={value ? '' : 'ai-board-slot__placeholder'}>{busy ? 'Saving…' : value || placeholder}</span>
        </button>
        {onClear && value && !locked && (
          <button type="button" className="ai-board-slot__clear" disabled={busy} onClick={onClear} aria-label={`Clear ${label}`}>
            <X size={14}/>
          </button>
        )}
        {locked && <Lock size={13} className="ai-board-slot__lock" aria-hidden/>}
      </div>
      {extra || <span/>}
    </div>
  );
}

// ── Create-app drawer ────────────────────────────────────────────────────────

function CreateAppDrawer({ providers, onClose, onStarted }: {
  providers: Provider[];
  onClose: () => void;
  onStarted: () => void;
}) {
  const [vulns, setVulns] = useState<ChallengeOption[]>([]);
  const [diffs, setDiffs] = useState<ChallengeOption[]>([]);
  const [vuln, setVuln] = useState('sql_injection');
  const [diff, setDiff] = useState('easy');
  const [provider, setProvider] = useState('fake');
  const [modelId, setModelId] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    botApi<{ vulnerabilities: ChallengeOption[]; difficulties: ChallengeOption[] }>('/challenges/options')
      .then(options => { setVulns(options.vulnerabilities); setDiffs(options.difficulties); })
      .catch(err => setError(errorText(err)));
  }, []);

  async function generate() {
    setBusy(true); setError('');
    try {
      await botApi('/challenges/generate', {
        vulnerability: vuln, difficulty: diff, decoy_endpoints: 0,
        provider, model_id: modelId || undefined, max_attempts: 3,
      });
      onStarted();
    } catch (err) {
      setError(errorText(err));
      setBusy(false);
    }
  }

  return (
    <div className="drawer-backdrop" onMouseDown={onClose}>
      <aside className="ops-drawer" onMouseDown={event => event.stopPropagation()}>
        <div className="drawer-heading">
          <div><span className="section-icon"><FlaskConical size={17}/></span><div><h2>Create vuln app</h2><p>It appears in Apps once it is verified.</p></div></div>
          <button className="icon-button" onClick={onClose} aria-label="Close"><X size={17}/></button>
        </div>
        <div className="deployment-form">
          <div className="form-row">
            <label className="drawer-field">
              <span>Exploit type</span>
              <select value={vuln} onChange={event => setVuln(event.target.value)}>
                {vulns.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
              </select>
            </label>
            <label className="drawer-field">
              <span>Difficulty</span>
              <select value={diff} onChange={event => setDiff(event.target.value)}>
                {diffs.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
              </select>
            </label>
          </div>
          <ProviderModelFields providers={providers} provider={provider} modelId={modelId} onProvider={setProvider} onModel={setModelId}/>
          {error && <div className="inline-alert" role="alert">{error}</div>}
        </div>
        <div className="drawer-footer">
          <span/>
          <button className="primary-button" disabled={busy} onClick={() => void generate()}>
            <Rocket size={15}/>{busy ? 'Starting…' : 'Create vuln app'}
          </button>
        </div>
      </aside>
    </div>
  );
}

// ── Board ────────────────────────────────────────────────────────────────────

export default function AiLabBoard({ providers, onOpenRun }: {
  providers: Provider[];
  onOpenRun: (runId: string) => void;
}) {
  const [plan, setPlan] = useState<MatchPlan | null>(null);
  const [challenges, setChallenges] = useState<BoardChallenge[]>([]);
  const [teams, setTeams] = useState<TeamStatus[]>([]);
  const [matchStatus, setMatchStatus] = useState<string | null>(null);
  const [dragging, setDragging] = useState<DragItem | null>(null);
  const [picked, setPicked] = useState<DragItem | null>(null);
  const [savingSlot, setSavingSlot] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  // Nothing is interactive until the first full load: before it, the board
  // cannot know whether a live match should lock it.
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(async () => {
    const botControllerState = Promise.all([
      botApi<MatchPlan>('/match-plan'),
      botApi<{ challenges: BoardChallenge[] }>('/challenges'),
      botApi<{ teams: TeamStatus[] }>('/status'),
    ]).then(([planBody, challengeBody, statusBody]) => {
      setPlan(planBody);
      setChallenges(challengeBody.challenges);
      setTeams(statusBody.teams);
    }).catch(err => setError(errorText(err)));

    const matchState = fetch(`${gameserverApiUrl}/api/match`, { cache: 'no-store' })
      .then(async response => {
        const body = await response.json() as { status?: string };
        setMatchStatus(response.ok ? body.status || null : null);
      })
      .catch(() => setMatchStatus(null));

    await Promise.all([botControllerState, matchState]);
    setLoaded(true);
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => window.clearInterval(timer);
  }, [load]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setPicked(null); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const players = playerOptions(providers);
  const apps = challenges.filter(isDeployableApp);
  const generating = challenges.filter(challenge => challenge.status === 'running').length;
  const locked = isLiveMatch(matchStatus);
  const pending = dragging || picked;
  const selected = plan?.selected_challenge || null;
  const deployed = plan?.deployed_challenge || null;

  // Every change goes to the server, and the board redraws from what the
  // server returns: a failed save leaves the slot exactly as it was.
  async function save(slotKey: string, action: () => Promise<void>) {
    setSavingSlot(slotKey); setError(''); setNotice(''); setPicked(null); setDragging(null);
    try {
      await action();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSavingSlot(null);
      void load();
    }
  }

  function placeApp(item: DragItem) {
    if (item.kind !== 'app') return;
    void save('app', async () => {
      setPlan(await botApi<MatchPlan>(`/challenges/${item.id}/select`, {}));
    });
  }

  function placePlayer(teamId: number, item: DragItem) {
    if (item.kind !== 'player') return;
    const player = players.find(option => option.id === item.id);
    if (!player) return;
    if (!player.available) {
      setError(`${player.label}: ${player.detail}.`);
      return;
    }
    const request = assignmentRequest(player, teamId);
    void save(`team-${teamId}`, async () => {
      setPlan(await botApi<MatchPlan>(request.path, request.body));
    });
  }

  async function startMatch() {
    setStarting(true); setError(''); setNotice('Deploying the app and starting players…');
    try {
      await botApi('/match-plan/prepare', {
        deploy_selected_challenge: Boolean(selected),
        challenge_run_id: selected?.id,
        start_agents: true,
      });
      const response = await fetch(`${gameserverApiUrl}/api/match/start`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${getOperatorToken()}`, 'Content-Type': 'application/json' },
        body: '{}',
      });
      const body = await response.json().catch(() => ({})) as { error?: string; code?: string };
      if (!response.ok) throw new Error(body.error || body.code || `match start failed with HTTP ${response.status}`);
      setNotice('Match started.');
    } catch (err) {
      setNotice('');
      setError(errorText(err));
    } finally {
      setStarting(false);
      void load();
    }
  }

  const playerFor = (teamId: number) => {
    const assignment = plan?.assignments.find(item => item.team_id === teamId);
    const id = playerIdForAssignment(assignment);
    return players.find(option => option.id === id) || {
      id, label: assignment?.config.provider ? `AI agent (${assignment.config.provider})` : 'AI agent', detail: '', kind: 'ai' as const, available: true,
    };
  };

  const canStart = matchStatus === 'CREATED' && !starting && !savingSlot;
  const startHint = matchStatus === null
    ? 'Gameserver unreachable'
    : locked
      ? null
      : matchStatus !== 'CREATED'
        ? `Match is ${matchStatus}: restart it in the Match tab first`
        : null;

  if (!loaded) {
    return (
      <section className="ai-board ai-board--loading" aria-busy="true" aria-label="AI Lab board">
        <div className="ai-board__loading" role="status">
          <span className="ai-board__spinner" aria-hidden/>
          Loading board…
        </div>
      </section>
    );
  }

  return (
    <section className="ai-board" aria-label="AI Lab board">
      <div className="ai-board__setup">
        <header className="ai-board__heading">
          <div>
            <span className="page-kicker">Next match</span>
            <p>Drag a card onto a slot, or click a card and then a slot.</p>
          </div>
          {matchStatus && <span className={`ai-board__status status-${matchStatus.toLowerCase()}`}>{matchStatus}</span>}
        </header>

        {locked && (
          <div className="ai-board__banner" role="status">
            <Lock size={14}/>A match is {matchStatus?.toLowerCase()}. The board is read-only; changes apply to the next match.
          </div>
        )}

        <Slot
          label="App"
          accepts="app"
          value={selected ? appLabel(selected) : null}
          placeholder={deployed ? `Keep current app (${appLabel(deployed)})` : 'Default demo app'}
          icon={<FlaskConical size={15}/>}
          locked={locked}
          busy={savingSlot === 'app'}
          pending={pending}
          onDropItem={placeApp}
        />

        <div className="ai-board__teams">
          {teams.map(({ id: teamId, running, deployment_id: runId }) => {
            const player = playerFor(teamId);
            return (
              <Slot
                key={teamId}
                label={`Team ${teamId}`}
                accepts="player"
                value={player.kind === 'human' ? null : player.label}
                placeholder="Human"
                icon={<PlayerIcon kind={player.kind}/>}
                locked={locked}
                busy={savingSlot === `team-${teamId}`}
                pending={pending}
                onDropItem={item => placePlayer(teamId, item)}
                onClear={() => void save(`team-${teamId}`, async () => {
                  setPlan(await botApi<MatchPlan>('/match-plan/agents/clear', { teams: [teamId] }));
                })}
                extra={running && runId ? (
                  <button type="button" className="ai-board-run-link" onClick={() => onOpenRun(runId)} title="Open this team's run in Runs">
                    <span className="ai-board-run-link__dot" aria-hidden/>Running<ExternalLink size={12}/>
                  </button>
                ) : null}
              />
            );
          })}
          {teams.length === 0 && <p className="empty-state">No teams reported by the bot controller.</p>}
        </div>

        <footer className="ai-board__footer">
          {startHint && <small>{startHint}</small>}
          <button className="primary-button" disabled={!canStart} onClick={() => void startMatch()}>
            <Rocket size={15}/>{starting ? 'Starting…' : 'Start match'}
          </button>
        </footer>

        {error && <div className="inline-alert" role="alert">{error}</div>}
        {notice && <div className="challenge-notice" role="status" aria-live="polite">{notice}</div>}
      </div>

      <aside className="ai-board__library" aria-label="Library">
        <div className="ai-board__library-heading">
          <h3>Apps</h3>
          <button className="icon-button" onClick={() => setCreateOpen(true)} aria-label="Create vuln app" title="Create vuln app"><Plus size={16}/></button>
        </div>
        <div className="ai-board__cards">
          {apps.map(app => (
            <LibraryCard
              key={app.id}
              item={{ kind: 'app', id: app.id }}
              title={appLabel(app)}
              detail={app.is_selected ? 'Selected for next match' : app.is_active ? 'Running in arena now' : `seed ${app.seed}`}
              icon={<FlaskConical size={15}/>}
              disabled={locked}
              picked={picked?.kind === 'app' && picked.id === app.id}
              onPick={setPicked}
              onDragState={setDragging}
            />
          ))}
          {apps.length === 0 && <p className="empty-state">No verified apps yet. Use + to create one.</p>}
          {generating > 0 && <p className="ai-board__generating">{generating} app{generating === 1 ? '' : 's'} generating…</p>}
        </div>

        <div className="ai-board__library-heading"><h3>Players</h3></div>
        <div className="ai-board__cards">
          {players.map(player => (
            <LibraryCard
              key={player.id}
              item={{ kind: 'player', id: player.id }}
              title={player.label}
              detail={player.detail}
              icon={<PlayerIcon kind={player.kind}/>}
              disabled={locked || !player.available}
              picked={picked?.kind === 'player' && picked.id === player.id}
              onPick={setPicked}
              onDragState={setDragging}
            />
          ))}
        </div>
      </aside>

      {createOpen && (
        <CreateAppDrawer
          providers={providers}
          onClose={() => setCreateOpen(false)}
          onStarted={() => {
            setCreateOpen(false);
            setNotice('Generating the app. It appears in Apps once it is verified.');
            void load();
          }}
        />
      )}
    </section>
  );
}
