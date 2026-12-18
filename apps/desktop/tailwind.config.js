/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          'Inter',
          'HarmonyOS Sans SC',
          'Microsoft YaHei UI',
          'PingFang SC',
          'system-ui',
          'sans-serif'
        ],
        mono: ['JetBrains Mono', 'Cascadia Code', 'ui-monospace', 'monospace']
      }
    }
  },
  plugins: []
};
