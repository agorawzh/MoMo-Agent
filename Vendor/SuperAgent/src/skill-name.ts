/** Use the exact same invocation name in DSH, prompt discovery and the editor. */
export const SKILL_PREFIX = 'dsh-superagent-'
export const skillName = (key: string, prefix = SKILL_PREFIX): string =>
  key === 'connectors' ? key : prefix + key
