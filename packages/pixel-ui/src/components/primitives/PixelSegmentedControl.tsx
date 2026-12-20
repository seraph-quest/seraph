export interface PixelSegmentedOption<T extends string> {
  value: T;
  label: string;
  title?: string;
  testId?: string;
  disabled?: boolean;
}

export interface PixelSegmentedControlProps<T extends string> {
  options: ReadonlyArray<PixelSegmentedOption<T>>;
  value: T;
  onChange: (value: T) => void;
  ariaLabel: string;
  className?: string;
}

export function PixelSegmentedControl<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  className = "",
}: PixelSegmentedControlProps<T>) {
  return (
    <div className={`px-mode-switcher ${className}`.trim()} role="group" aria-label={ariaLabel}>
      {options.map((opt) => (
        <button
          key={opt.value}
          type="button"
          className="px-mode-btn"
          title={opt.title}
          aria-pressed={value === opt.value}
          data-testid={opt.testId}
          disabled={opt.disabled}
          onClick={() => onChange(opt.value)}
        >
          {opt.label}
        </button>
      ))}
    </div>
  );
}
