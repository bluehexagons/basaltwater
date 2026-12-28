export type Observation = { name: string; habitat: "rock" | "sand" };
export function onRocks(log: readonly Observation[]): Observation[] {
  return log.filter((entry) => entry.habitat === "rock");
}
