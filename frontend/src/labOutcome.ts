import { CheckCircle2, CircleSlash, OctagonX, ShieldAlert, TriangleAlert, type LucideIcon } from 'lucide-react'
import type { Tone } from './format'

export const OUTCOME: Record<string, { label: string; tone: Tone; sentence: string; icon: LucideIcon }> = {
  recovered: { label: 'Recovered and verified', tone: 'ok', sentence: 'The agents found the root cause, fixed it, and a real transaction proves the system works again.', icon: CheckCircle2 },
  recovery_failed: { label: 'Recovery failed', tone: 'bad', sentence: 'An action ran but the system was not verified healthy. No false success was claimed.', icon: OctagonX },
  blocked_by_safety: { label: 'Safety blocked the action', tone: 'warn', sentence: 'The rule-based Safety agent refused the proposed action. Nothing was executed.', icon: ShieldAlert },
  analysis_failed: { label: 'Analysis failed', tone: 'bad', sentence: 'Diagnosis or Planning could not produce a usable result, so nothing was executed.', icon: OctagonX },
  not_detected: { label: 'Not detected', tone: 'bad', sentence: 'No alarm was opened in time.', icon: OctagonX },
  timed_out: { label: 'Agents timed out', tone: 'bad', sentence: 'An alarm opened but the agents did not finish in time.', icon: OctagonX },
  stopped: { label: 'Stopped by operator', tone: 'mute', sentence: 'The experiment was stopped and the fault was removed.', icon: CircleSlash },
  partially_recovered: { label: 'Partially recovered', tone: 'warn', sentence: 'Some faults were fixed and verified; others remain.', icon: TriangleAlert },
  needs_attention: { label: 'Needs attention', tone: 'warn', sentence: 'No safe automatic action exists for (some of) the faults: a person has to look.', icon: TriangleAlert },
  inconclusive: { label: 'Inconclusive', tone: 'mute', sentence: 'Not enough evidence to verify the result.', icon: CircleSlash },
  unknown: { label: 'No recovery executed', tone: 'mute', sentence: 'The analysis finished without executing a recovery.', icon: CircleSlash },
}
