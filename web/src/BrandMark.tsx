/** Quarry pickaxe brand mark — shares geometry with public/favicon.svg. */
export default function BrandMark() {
  return (
    <svg
      className="brand-mark"
      viewBox="0 0 64 64"
      width="22"
      height="22"
      aria-hidden="true"
    >
      <path
        d="M19 15Q51 13 49 45Q37 27 19 15Z"
        fill="currentColor"
      />
      <path
        d="M44 20 15 49"
        fill="none"
        stroke="currentColor"
        strokeWidth="6.5"
        strokeLinecap="round"
      />
    </svg>
  );
}
