import { mergeProviders, type Provider } from './providers';

// Pure helpers for the AI Lab board: which players exist, how a saved
// assignment maps back to a player card, and the request each drop sends.

export type PlayerId = 'human' | 'scripted' | `ai:${string}`;

export interface PlayerOption {
  id: PlayerId;
  label: string;
  detail: string;
  kind: 'human' | 'scripted' | 'ai';
  provider?: string;
  available: boolean;
}

export interface BoardAssignment {
  team_id: number;
  assignment_kind: 'attack_defense' | 'scripted';
  config: { provider?: string; model_id?: string; planner?: string };
}

export interface BoardChallenge {
  id: string;
  challenge_id: string | null;
  status: string;
  vulnerability: string;
  difficulty: string;
  seed: number;
  is_selected?: boolean;
  is_active?: boolean;
  artifact?: { validation?: { deployable?: boolean } } | null;
}

export type DragItem = { kind: 'app'; id: string } | { kind: 'player'; id: PlayerId };

export const SCRIPTED_ACTIONS = ['recon.health', 'exploit.path_traversal', 'exploit.cmdi', 'exploit.sqli'];
export const AGENT_ACTIONS = [
  'attack.recon',
  'attack.exploit',
  'defend.inspect_files',
  'defend.run_checker',
  'defend.apply_patch',
  'defend.run_exploit_regression',
];

const AI_PROVIDER_ORDER = ['fake', 'openai', 'gemini'];
const AI_PROVIDER_NAMES: Record<string, string> = { fake: 'Fake', openai: 'OpenAI', gemini: 'Gemini' };

export function playerOptions(providers: Provider[]): PlayerOption[] {
  const byId = new Map(mergeProviders(providers).map(p => [p.id, p]));
  const ai = AI_PROVIDER_ORDER.flatMap((id): PlayerOption[] => {
    const provider = byId.get(id);
    if (!provider) return [];
    return [{
      id: `ai:${id}`,
      label: `AI agent (${AI_PROVIDER_NAMES[id]})`,
      detail: provider.available ? 'Attacks and patches with a model' : 'API key not detected',
      kind: 'ai',
      provider: id,
      available: provider.available,
    }];
  });
  return [
    { id: 'human', label: 'Human', detail: 'No bot; a person plays this team', kind: 'human', available: true },
    { id: 'scripted', label: 'Scripted bot', detail: 'Fixed exploits for the demo app', kind: 'scripted', available: true },
    ...ai,
  ];
}

export function playerIdForAssignment(assignment: BoardAssignment | undefined): PlayerId {
  if (!assignment) return 'human';
  if (assignment.assignment_kind === 'scripted') return 'scripted';
  return `ai:${assignment.config.provider || 'fake'}`;
}

export function assignmentRequest(player: PlayerOption, teamId: number): { path: string; body: Record<string, unknown> } {
  if (player.kind === 'human') {
    return { path: '/match-plan/agents/clear', body: { teams: [teamId] } };
  }
  const ai = player.kind === 'ai';
  return {
    path: '/match-plan/agents',
    body: {
      teams: [teamId],
      assignment_kind: ai ? 'attack_defense' : 'scripted',
      planner: ai ? 'model' : 'recon_first',
      bot_name: `${ai ? 'AttackDefenseAgent' : 'Scripted bot'} (T${teamId})`,
      ...(ai ? { provider: player.provider } : {}),
      actions: ai ? AGENT_ACTIONS : SCRIPTED_ACTIONS,
      target_policy: 'all_opponents',
      target_teams: [],
      loop_interval: 30,
      stop_on_success: false,
      flag_re: 'FLAG\\{[a-f0-9]{32}\\}',
      timeout: 10,
    },
  };
}

export const isDeployableApp = (challenge: BoardChallenge) =>
  challenge.status === 'published' && Boolean(challenge.artifact?.validation?.deployable);

export const appLabel = (challenge: Pick<BoardChallenge, 'vulnerability' | 'difficulty'>) =>
  `${challenge.vulnerability.replace(/_/g, ' ')} · ${challenge.difficulty}`;

/** A match that is running or paused is live: the board only shows it. */
export const isLiveMatch = (status: string | null) => status === 'RUNNING' || status === 'PAUSED';

export function parseDragItem(raw: string): DragItem | null {
  try {
    const value = JSON.parse(raw) as Partial<DragItem>;
    if (value.kind === 'app' && typeof value.id === 'string') return { kind: 'app', id: value.id };
    if (value.kind === 'player' && typeof value.id === 'string') return { kind: 'player', id: value.id as PlayerId };
  } catch {
    // Not one of ours (e.g. text dragged from elsewhere).
  }
  return null;
}
