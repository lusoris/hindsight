"use client";

import { useTranslations } from "next-intl";
import { ConstellationCanvas, type ConstellationProps } from "./constellation";

/** The constellation with the control plane's translations. */
export function Constellation(props: Omit<ConstellationProps, "t">) {
  const t = useTranslations("constellation");
  return <ConstellationCanvas {...props} t={t} />;
}
