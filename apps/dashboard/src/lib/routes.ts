/** Values the router validates search params against. They live here, not in the pages,
 * so importing them doesn't pull a lazily loaded page into the main bundle. */
export const COST_RANGES = [7, 30, 90] as const;
export type CostRange = (typeof COST_RANGES)[number];

export const SETTINGS_TABS = ["general", "keys", "members", "control"] as const;
export type SettingsTab = (typeof SETTINGS_TABS)[number];
