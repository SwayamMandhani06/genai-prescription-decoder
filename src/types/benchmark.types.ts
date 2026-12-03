export interface ResearchMetric {
  id: string;
  metric: string;
  definition: string;
  traditionalOcr: string; // e.g. "Baseline comparison or N/A"
  generalVlm: string; // e.g. "Zero-shot baseline capability"
  auraRxModel: string; // e.g. "Measured DawaAI result"
  improvement: string;
  isLowerBetter: boolean;
  isIllustrative?: boolean;
}

export interface DatasetSummary {
  name: string;
  sampleCount: number | string;
  origin: string;
  doctorSpecialties: string[];
  handwritingStyles: string;
  statusTag?: string;
}
