/*
 * foresight.js — 客観ファクター・レンズ（実データのみ・主観/事前分布なし）
 *
 * 手書きの後知恵アーキタイプ（旧KIOXIA/NVDA基準）と静的サブスコアは全廃。
 * スコアはすべて pipeline/factors.py が実データから算出した客観ファクターの
 * 横断パーセンタイル（live/foresight.json）に由来する。
 */

// ── 6つの客観ファクター（学術レポート準拠） ────────────────
const FORESIGHT_PILLARS = [
  { key: 'operating_leverage', label: '営業レバレッジ', short: 'DOL', color: 'var(--warn)',
    desc: 'Δ営業利益% / Δ売上%（Novy-Marx 2011）。需要回復時の利益の非線形な爆発力' },
  { key: 'cost_stickiness', label: 'コスト硬直性', short: 'STICKY', color: '#f0abfc',
    desc: 'Weiss(2010)。売上減でも費用を落とさない＝将来の稼働に備えた戦略的固定費' },
  { key: 'survival_dd', label: '距離デフォルト', short: 'MERTON', color: 'var(--accent-3)',
    desc: 'Bharath-Shumway(2008) naive Merton。市場ベースの生存力（高いほど倒産から遠い）' },
  { key: 'rnd_intensity', label: 'R&D強度', short: 'R&D', color: 'var(--accent-2)',
    desc: 'Chan et al.(2001)。R&D費/年次売上（100%で頭打ち＝売上ほぼゼロ銘柄の過大評価を防止）。R&D未計上（採金業等）は中立ではなく0として採点（学術慣行）' },
  { key: 'contrarian_inflection', label: '逆張り変曲', short: 'CONTRA', color: 'var(--danger)',
    desc: '52週高値からのドローダウン×前向きな成長。50日移動平均未回復（下落継続中）は半減し、落ちるナイフを変曲と誤認しない' },
  { key: 'capital_momentum', label: '資金の勢い', short: 'FLOW', color: 'var(--accent)',
    desc: '52週位置＋時変ベータ＋A/D蓄積60日（全て日次鮮度）。遅効の13F・機関保有率は採点外の参考表示に分離' },
  { key: 'holding_trend', label: '保有期間トレンド', short: 'HOLD', color: 'var(--accent-deep, var(--accent))',
    desc: '推定保有期間(発行株数/平均出来高)の前年比変化。正=回転低下＝長期保有者の買い集め（Tiingo 2年出来高）' },
  { key: 'earnings_drift', label: '決算ドリフト', short: 'PEAD', color: '#e8590c',
    desc: 'PEAD(Bernard&Thomas 1989)。直近EPSサプライズ%×時間減衰(90日)。数週間スケールで最頑健のアノマリー' },
  { key: 'value_yield', label: 'FCF利回り', short: 'VALUE', color: '#12b886',
    desc: 'FCF/時価総額（Fama-French系バリューの現代版）。バリュー株発掘の直接尺度。負値=キャッシュ燃焼も情報' },
];

// 既定ウェイト（learning.DEFAULT_WEIGHTS と一致。採点実績で自己調整される）
// 2026-12-07: factor_sense実測ICに基づき錨を改訂（value_yield 8→16 等。根拠は learning.py 参照）
const FORESIGHT_DEFAULT_WEIGHTS = {
  operating_leverage: 15, cost_stickiness: 8, survival_dd: 16,
  rnd_intensity: 5, contrarian_inflection: 5, capital_momentum: 12,
  holding_trend: 12, earnings_drift: 11, value_yield: 16,
};

// 任意のファクターオブジェクトから合成スコアを算出
function foresightCompositeFrom(factors, weights) {
  if (!factors) return 0;
  const W = weights || FORESIGHT_DEFAULT_WEIGHTS;
  const tot = Object.values(W).reduce((a, b) => a + b, 0) || 1;
  const s = FORESIGHT_PILLARS.reduce((acc, p) => acc + (factors[p.key] || 0) * (W[p.key] || 0), 0) / tot;
  return Math.max(0, Math.min(100, s));
}

