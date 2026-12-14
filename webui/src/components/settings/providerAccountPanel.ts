/** Supply an action only when the account source implements it. Layout and order belong to the panel. */
type AccountAction = { label: string; title?: string; expanded?: boolean; run: () => void }
export type ProviderAccountActions = { add?: AccountAction; sync?: AccountAction; importLocal?: AccountAction }
export type ProviderAccountRow = { id: string; label: string; description: string; selected: boolean }
