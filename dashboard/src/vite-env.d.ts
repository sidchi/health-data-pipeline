/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Where to fetch the --daily JSON from. Defaults to the bundled synthetic sample. */
  readonly VITE_DAILY_URL?: string;
  /** Link to the weekly insight reports; "" hides it. Defaults to "insights/". */
  readonly VITE_INSIGHTS_URL?: string;
}
