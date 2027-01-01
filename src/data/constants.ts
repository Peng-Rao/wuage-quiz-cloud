// 学段学科、年级、试卷类型等固定选项，以及题型分值、难度分档。

export type QType = '单选题' | '多选题' | '填空题' | '解答题'
export type Difficulty = '容易' | '适中' | '较难'

export const STAGES: Record<string, string[]> = {
  小学: ['语文', '数学', '英语', '科学', '道德与法治'],
  初中: ['语文', '数学', '英语', '物理', '化学', '生物', '历史', '地理', '道德与法治'],
  高中: ['语文', '数学', '英语', '物理', '化学', '生物', '历史', '地理', '政治', '信息技术'],
}

/** 试卷属性的候选项（试卷解析的自动分类、试卷库的属性编辑共用） */
export const GRADES: Record<string, string[]> = {
  小学: ['一年级', '二年级', '三年级', '四年级', '五年级', '六年级'],
  初中: ['初一', '初二', '初三'],
  高中: ['高一', '高二', '高三'],
}
export const PAPER_TYPES = ['期中考试', '期末考试', '月考', '单元测试', '模拟考试', '高考真题', '中考真题']
export const TEXTBOOKS = ['人教A版（2019）', '人教B版（2019）', '北师大版（2019）', '苏教版（2019）', '湘教版（2019）']

export const SCORE: Record<QType, number> = { 单选题: 5, 多选题: 6, 填空题: 5, 解答题: 12 }
export const TYPE_ORDER: QType[] = ['单选题', '多选题', '填空题', '解答题']
export const CN_NUM = ['一', '二', '三', '四']

/** 难度系数 0–1，越高越难，1 为最难（约等于 1 − 预估得分率） */
export const coefToDiff = (c: number): Difficulty => (c <= 0.3 ? '容易' : c <= 0.6 ? '适中' : '较难')
/** 「调整难度」循环时使用的代表系数 */
export const DIFF_COEFS = [0.18, 0.42, 0.68]
