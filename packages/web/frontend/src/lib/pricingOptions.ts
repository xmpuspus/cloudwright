const tiers = ["on_demand", "reserved_1yr", "reserved_3yr", "spot"] as const;
const profiles = ["small", "medium", "large", "enterprise"] as const;

export interface PricingOptions {
  pricing_tier: typeof tiers[number];
  workload_profile?: typeof profiles[number] | null;
}

function supported<T extends string>(value: unknown, choices: readonly T[]): T | undefined {
  return choices.find((choice) => choice === value);
}

export function pricingOptions(metadata: unknown): PricingOptions {
  const spec = metadata as { workload_profile?: unknown; design_pricing?: Partial<PricingOptions> } | undefined;
  const pricing = spec?.design_pricing;
  return {
    pricing_tier: supported(pricing?.pricing_tier, tiers) ?? "on_demand",
    workload_profile: pricing?.workload_profile === null
      ? null
      : supported(pricing?.workload_profile, profiles) ?? supported(spec?.workload_profile, profiles),
  };
}
