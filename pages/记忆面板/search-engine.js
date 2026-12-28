/* ============================================================
   记忆面板 · 全局模糊搜索引擎（零依赖）
   5 层融合打分：
     1) 精确 / 前缀 / 子串 / 多词协同
     2) 中文无空格 2-gram 软覆盖
     3) 双向同义词与旧称别名库
     4) 常用汉字拼音全拼与首字母（含多音字）
     5) 1 字错字容错（Damerau-Levenshtein + 紧凑有序子序列）
   ============================================================ */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.MemorySearchEngine = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this, function (globalRoot) {
  "use strict";

  // 3,770 常用汉字（GB2312 一级字全集 + 配置 schema 与面板词表）按拼音音节分组
  const PINYIN_BY_SYLLABLE = {a:"啊阿",ai:"哀哎唉埃挨爱癌皑矮碍艾蔼隘",an:"俺安岸按暗案氨胺鞍",ang:"昂盎肮",ao:"傲凹奥懊敖澳熬翱袄",ba:"八叭吧坝巴扒把拔捌爸疤笆罢耙芭跋霸靶",bai:"佰拜摆柏白百稗败",ban:"伴办半扮扳拌搬斑板版班瓣绊般颁",bang:"傍帮梆棒榜磅绑膀蚌谤邦镑",bao:"保包堡宝报抱暴爆胞苞薄褒豹雹饱鲍",bei:"倍北卑呗备悲惫杯焙狈碑背被贝辈钡",ben:"奔本笨苯",beng:"崩泵甭绷蹦迸",bi:"壁币庇弊彼必敝比毕毖毙痹碧笔臂蓖蔽逼避鄙闭陛鼻",bian:"便卞变扁编贬辨辩辫边遍鞭",biao:"彪标膘表",bie:"别憋瘪鳖",bin:"宾彬摈斌滨濒",bing:"丙兵冰并柄炳病秉饼",bo:"伯剥勃博卜帛拨搏播波渤玻箔脖膊舶菠钵铂驳",bu:"不哺埠布怖捕步簿补部",ca:"擦",cai:"彩才材猜睬菜蔡裁财踩采",can:"参惨惭掺残灿蚕餐黪",cang:"仓沧舱苍藏",cao:"操曹槽糙草",ce:"侧册厕测策",ceng:"层曾蹭",cha:"叉察岔差插搽查碴茬茶诧",chai:"拆柴豺",chan:"产搀缠蝉谗铲阐颤馋",chang:"倡偿厂唱场尝常敞昌猖畅肠",chao:"吵嘲巢抄朝潮炒超钞",che:"彻扯掣撤澈车",chen:"尘忱晨沉臣衬趁辰郴陈",cheng:"乘呈城惩成承撑橙澄秤称程诚逞骋",chi:"侈吃尺弛持斥池炽痴翅耻赤迟驰齿",chong:"充冲宠崇虫",chou:"丑仇愁抽畴瞅稠筹绸臭踌酬",chu:"储出初厨处搐楚橱滁畜矗础触躇锄除雏",chuai:"揣",chuan:"串传喘川椽穿船",chuang:"创幢床疮窗闯",chui:"吹垂捶椎炊锤",chun:"唇春椿淳纯蠢醇",chuo:"戳绰",ci:"伺刺慈次此瓷疵磁茨词赐辞雌",cong:"丛从匆囱聪葱",cou:"凑",cu:"促簇粗醋",cuan:"窜篡蹿",cui:"催崔摧淬瘁粹翠脆",cun:"存寸村",cuo:"挫措搓撮磋错",da:"哒大打搭瘩答达",dai:"代傣呆带待怠戴歹殆袋贷逮",dan:"丹但单弹惮担掸旦氮淡耽胆蛋诞郸",dang:"党当挡档荡",dao:"倒刀到导岛悼捣盗祷稻蹈道",de:"得德的",deng:"凳灯登瞪等蹬邓",di:"低地堤嫡帝底弟抵敌涤滴狄笛第缔翟蒂迪递",dian:"佃典垫奠店惦掂殿淀滇点电甸碘靛颠",diao:"凋刁叼吊掉碉调钓雕",die:"叠爹碟蝶谍跌迭",ding:"丁叮定盯订钉锭顶鼎",diu:"丢",dong:"东侗冬冻动恫懂栋洞董",dou:"兜抖斗痘豆逗都陡",du:"堵妒度杜毒渡犊独督睹肚读赌镀",duan:"断段短端缎锻",dui:"兑堆对队",dun:"吨囤墩敦盾蹲遁钝顿",duo:"剁哆垛堕多夺惰掇朵舵跺躲",e:"俄厄娥峨恶扼蛾讹遏鄂额饿鹅",en:"恩",er:"二儿尔洱而耳贰饵",fa:"乏伐发法珐筏罚阀",fan:"凡反帆樊泛烦犯番矾繁翻范藩贩返钒饭",fang:"仿坊妨房放方纺肪芳访防",fei:"匪吠啡废沸肥肺菲诽费非飞",fen:"份分吩坟奋忿愤氛汾焚粉粪纷芬酚",feng:"丰冯凤奉封峰枫烽疯缝蜂讽逢锋风",fou:"否",fu:"付伏佛俘俯傅副咐复夫妇孵富幅府弗扶抚拂敷斧服氟浮涪父甫福符缚肤腐腑腹袱覆讣负赋赴辅辐釜阜附",ga:"嘎噶",gai:"改概溉盖该钙",gan:"干感敢杆柑甘秆竿肝赣赶",gang:"冈刚岗杠港纲缸肛钢",gao:"告搞皋稿篙糕羔膏镐高",ge:"个割各咯哥戈搁格歌疙胳葛铬阁隔革鸽",gei:"给",gen:"根跟",geng:"埂庚更梗羹耕耿",gong:"供公共功宫工巩弓恭拱攻汞贡躬龚",gou:"勾垢够构沟狗苟购钩",gu:"估古咕固姑孤故沽箍股菇蛊谷辜雇顾骨鼓",gua:"刮剐寡挂瓜褂",guai:"乖怪拐",guan:"关冠官惯棺灌管罐观贯馆",guang:"光广逛",gui:"傀刽圭归柜桂炔瑰癸硅规诡贵跪轨闺鬼龟",gun:"棍滚辊",guo:"国果裹过郭锅",ha:"哈蛤",hai:"亥孩害氦海还骇骸",han:"函含喊寒悍憨憾捍撼旱汉汗涵焊罕翰邯酣韩",hang:"夯杭航",hao:"号嚎壕好毫浩耗豪貉郝",he:"何合呵和喝核河涸盒禾荷菏褐贺赫阂鹤",hei:"嘿黑",hen:"很恨狠痕",heng:"亨哼恒横衡",hong:"哄宏弘洪烘红虹轰鸿",hou:"侯候厚后吼喉猴",hu:"乎互呼唬壶弧忽户护沪湖狐瑚糊胡葫虎蝴",hua:"划化华哗滑猾画花话",huai:"坏徊怀槐淮",huan:"唤宦幻患换桓欢涣焕环痪缓豢",huang:"凰幌恍惶慌晃煌皇磺簧荒蝗谎黄",hui:"会卉回徽恢悔惠慧挥晦毁汇灰烩秽绘蛔讳诲贿辉",hun:"婚昏浑混荤魂",huo:"伙惑或活火祸获豁货霍",ji:"伎冀几击剂即及吉圾基妓姬嫉季寂寄己忌急悸技挤既机极棘汲济激畸疾祭积稽箕籍级纪继绩缉肌脊蓟藉计讥记辑迹际集饥鸡",jia:"价佳假加嘉夹嫁家架枷甲稼茄荚贾钾颊驾",jian:"件俭健兼减剑剪坚奸尖建拣捡柬检歼涧渐溅煎监硷碱笺简箭缄肩舰艰茧荐见贱践鉴键间饯",jiang:"僵匠奖姜将桨江浆疆蒋讲酱降",jiao:"交侥剿叫娇搅教椒浇焦狡矫礁窖绞缴胶脚蕉角轿较郊酵铰饺骄",jie:"介借劫姐届戒截捷接揭杰洁界疥皆睫秸竭结节芥街解诫阶",jin:"仅今劲尽巾斤晋津浸烬禁筋紧襟谨近进金锦靳",jing:"井京兢净境径惊敬景晶痉睛竞竟粳精经茎荆警镜靖静颈鲸",jiong:"炯窘",jiu:"久九厩咎就揪救旧灸玖疚究纠臼舅酒韭",ju:"举俱具剧句咀局居巨惧拒拘据桔沮炬狙疽矩聚菊距踞锯鞠驹",juan:"倦卷娟捐眷绢鹃",jue:"倔决嚼抉掘撅攫爵绝觉诀",jun:"俊军君均峻浚竣菌郡钧骏",ka:"卡咖喀",kai:"凯开慨揩楷",kan:"刊勘坎堪槛看砍",kang:"亢康慷扛抗炕糠",kao:"拷烤考靠",ke:"克刻可咳坷壳客柯棵渴磕科苛课颗",ken:"啃垦恳肯",keng:"吭坑",kong:"孔恐控空",kou:"口寇扣抠",ku:"哭库枯窟苦裤酷",kua:"垮夸挎胯跨",kuai:"侩块快筷",kuan:"宽款",kuang:"况匡旷框狂眶矿筐",kui:"亏奎岿愧溃盔窥葵馈魁",kun:"困坤捆昆",kuo:"廓扩括阔",la:"啦喇垃拉腊蜡辣",lai:"来莱赖",lan:"兰婪岚懒拦揽栏滥澜烂篮缆蓝览谰阑",lang:"廊朗榔浪狼琅郎",lao:"佬劳姥捞涝潦烙牢老酪",le:"乐了肋",lei:"儡勒嘞垒擂泪磊类累蕾镭雷",leng:"冷棱楞",li:"丽例俐傈利力励历厉厘吏哩李栗梨沥漓犁狸理璃痢砾礼离立篱粒荔莉里隶鲤黎",lia:"俩",lian:"帘廉怜恋敛涟炼练联脸莲连链镰",liang:"两亮凉晾梁粮粱良谅辆量",liao:"僚寥廖撂撩料燎疗聊辽镣",lie:"列劣烈猎裂",lin:"临凛吝拎林淋琳磷赁邻霖鳞",ling:"令伶凌另岭灵玲羚菱铃陵零领龄",liu:"六刘柳榴流浏溜琉留瘤硫馏",long:"咙垄拢窿笼聋陇隆龙",lou:"娄搂楼漏篓陋",lu:"卢卤庐录戮掳潞炉碌禄芦虏赂路陆露颅鲁鹿麓",luan:"乱卵孪峦挛滦",lun:"仑伦抡沦纶论轮",luo:"啰洛箩络罗萝落螺裸逻锣骆骡",lv:"侣吕屡履律旅氯滤率绿缕虑铝驴",lve:"掠略",ma:"吗嘛妈玛码蚂马骂麻",mai:"买卖埋脉迈麦",man:"慢曼满漫瞒蔓蛮谩馒",mang:"忙氓盲芒茫莽",mao:"冒卯帽毛猫矛茂茅貌贸铆锚",me:"么",mei:"妹媒媚寐昧枚梅每没煤玫眉美酶镁霉",men:"们门闷",meng:"孟梦檬猛盟萌蒙锰",mi:"密幂弥泌眯秘米糜蜜觅谜迷醚靡",mian:"免冕勉娩棉眠绵缅面",miao:"喵妙庙描渺瞄秒苗藐",mie:"灭蔑",min:"悯抿敏民皿闽",ming:"冥名命明螟铭鸣",miu:"谬",mo:"墨寞抹摩摸摹末模沫漠磨膜莫蘑陌魔默",mou:"某牟谋",mu:"亩募墓姆幕慕拇暮木母牡牧目睦穆",n:"嗯",na:"呐哪娜拿纳那钠",nai:"乃奈奶氖耐",nan:"南男难",nang:"囊",nao:"恼挠淖脑闹",ne:"呢",nei:"内馁",nen:"嫩",neng:"能",ni:"你倪匿妮尼拟昵泥溺腻逆霓",nian:"年念拈捻撵碾蔫辗",niang:"娘酿",niao:"尿鸟",nie:"啮孽捏涅聂镊镍",nin:"您",ning:"凝宁拧柠泞狞",niu:"扭牛纽钮",nong:"农弄浓脓",nu:"努奴怒",nuan:"暖",nuo:"懦挪糯诺",nv:"女",nve:"疟虐",o:"哦",ou:"偶呕欧殴沤藕鸥",pa:"啪帕怕爬琶趴",pai:"徘拍排派湃牌",pan:"判叛攀潘畔盘盼磐",pang:"乓庞旁耪胖",pao:"刨咆抛泡炮袍跑",pei:"佩呸培沛胚裴赔配陪",pen:"喷盆",peng:"彭抨捧朋棚澎烹砰硼碰篷膨蓬鹏",pi:"僻劈匹啤坯屁批披毗琵疲痞皮砒脾譬辟霹",pian:"偏片篇骗",piao:"漂瓢票缥飘",pie:"撇瞥",pin:"品拼聘贫频",ping:"乒凭坪屏平瓶苹萍评",po:"坡婆泊泼破粕迫颇魄",pou:"剖",pu:"仆圃埔扑普曝朴浦瀑脯莆菩葡蒲谱铺",qi:"七乞企其凄启器奇契妻岂崎弃戚旗期柒栖棋欺歧气汽沏泣漆畦砌祁祈脐讫起迄骑齐",qia:"恰掐洽",qian:"乾仟倩前千堑嵌扦欠歉浅潜牵签谦谴迁遣钎钱钳铅黔",qiang:"呛墙强抢枪羌腔蔷",qiao:"乔侨俏峭巧悄撬敲桥橇瞧窍翘锹鞘",qie:"且切怯窃",qin:"亲侵勤寝擒沁琴禽秦芹钦",qing:"倾卿庆情擎晴氢氰清请轻青顷",qiong:"琼穷",qiu:"丘囚求泅球秋邱酋",qu:"区去取娶屈曲渠蛆趋趣躯驱龋",quan:"全券劝圈拳权泉犬痊醛颧",que:"却榷瘸确缺雀鹊",qun:"群裙",ran:"冉染然燃",rang:"嚷壤攘瓤让",rao:"扰绕饶",re:"惹热",ren:"人仁任刃壬妊忍纫认韧",reng:"仍扔",ri:"日",rong:"冗容戎溶熔绒茸荣蓉融",rou:"揉柔肉",ru:"乳儒入如孺汝茹蠕褥辱",ruan:"软阮",rui:"瑞蕊锐",run:"润闰",ruo:"弱若",sa:"撒洒萨",sai:"塞腮赛鳃",san:"三伞叁散",sang:"丧嗓桑",sao:"嫂扫搔骚",se:"涩瑟色",sen:"森",seng:"僧",sha:"傻刹厦啥杀沙煞砂纱莎",shai:"晒筛",shan:"删善山扇擅杉汕煽珊缮膳苫衫赡闪陕",shang:"上伤商墒尚晌裳赏",shao:"勺哨少捎梢烧稍绍芍邵韶",she:"奢射慑摄涉社舌舍蛇设赊赦",shen:"什伸呻娠婶审慎沈深渗甚申砷神绅肾身",sheng:"剩升圣声牲生甥盛省绳胜",shi:"世事仕似使侍势匙十史嗜噬士失始实室尸屎市师式恃拭拾施时是柿氏湿狮矢石示虱蚀视誓识试诗适逝释食饰驶",shou:"兽受售守寿手授收瘦首",shu:"书叔墅孰属庶恕戍抒数暑曙术束枢树梳殊淑漱熟疏竖署舒蔬薯蜀赎输述黍鼠",shua:"刷耍",shuai:"帅摔甩衰",shuan:"拴栓",shuang:"双爽霜",shui:"水睡税谁",shun:"吮瞬舜顺",shuo:"朔烁硕说",si:"丝司嗣嘶四寺巳思撕斯死私肆饲",song:"宋怂松耸讼诵送颂",sou:"嗽搜擞艘",su:"俗僳塑宿溯粟素肃苏诉速酥",suan:"算蒜酸",sui:"岁碎祟穗绥虽遂隋随隧髓",sun:"孙损笋",suo:"唆所梭琐索缩蓑锁",ta:"他塌塔她它挞獭踏蹋",tai:"台太态抬汰泰胎苔酞",tan:"叹坍坛坦探摊檀毯滩潭炭痰瘫碳袒谈谭贪",tang:"倘唐堂塘搪棠汤淌烫糖膛趟躺",tao:"套掏桃涛淘滔绦萄讨逃陶",te:"特",teng:"疼腾藤誊",ti:"体剃剔啼嚏屉惕提替梯涕踢蹄锑题",tian:"填天恬添甜田腆舔",tiao:"挑条眺跳迢",tie:"帖贴铁",ting:"亭停厅听庭廷挺汀烃艇",tong:"同彤捅桐桶痛瞳童筒统通酮铜",tou:"偷头投透",tu:"兔凸吐图土屠徒涂秃突途",tuan:"团湍",tui:"推腿蜕褪退颓",tun:"吞屯臀",tuo:"唾妥托拓拖椭脱陀驮驼鸵",wa:"哇娃挖洼瓦蛙袜",wai:"外歪",wan:"万丸婉完宛弯惋挽晚湾烷玩皖碗腕豌顽",wang:"亡妄往忘旺望枉汪王网",wei:"为伟伪位卫危味唯喂围委威尉尾巍微惟慰未桅渭潍畏纬维胃苇萎蔚谓违韦魏",wen:"吻文温瘟稳紊纹蚊问闻",weng:"嗡瓮翁",wo:"卧我挝握斡沃涡窝蜗",wu:"乌五伍侮务勿午吴吾呜坞屋巫悟戊捂无晤梧武毋污物舞芜诬误钨雾",xi:"习吸喜嘻夕媳希席息悉惜戏昔晰析檄汐洗溪烯熄熙牺犀矽硒稀系细膝袭西铣锡隙",xia:"下侠匣吓夏峡暇狭瞎虾辖霞",xian:"仙先县咸嫌宪弦掀显涎献现纤线羡腺舷衔贤锨闲限险陷馅鲜",xiang:"乡享像厢向响巷想橡湘相祥箱翔襄详象镶项香",xiao:"哮啸嚣孝宵小效晓校消淆硝笑肖萧销霄",xie:"些写协卸屑懈挟携斜械楔歇泄泻胁蝎蟹谐谢邪鞋",xin:"信心忻新欣芯薪衅辛锌",xing:"兴刑型姓幸形性惺星杏猩腥行邢醒",xiong:"兄凶匈汹熊胸雄",xiu:"休修嗅朽秀绣羞袖锈",xu:"叙吁嘘墟婿序徐恤戌旭絮绪续蓄虚许酗需须",xuan:"喧宣悬旋渲玄癣眩绚轩选",xue:"削学穴薛血雪靴",xun:"勋寻巡循旬殉汛熏训讯询迅逊驯",ya:"丫亚压呀哑崖押涯牙芽蚜衙讶轧雅鸦鸭",yan:"严厌咽唁堰奄宴岩延彦掩沿淹演炎烟焉焰燕盐眼研砚艳蜒衍言谚阉阎雁颜验",yang:"仰佯养央扬杨样殃氧洋漾疡痒秧羊阳鸯",yao:"咬妖姚尧摇瑶窑耀腰舀药要谣遥邀钥",ye:"业也冶叶噎夜掖曳椰液爷耶腋野页",yi:"一义乙亦亿以仪伊依倚医壹夷姨宜屹已异彝役忆意抑揖易椅毅沂溢疑疫益矣移绎翌翼肄胰臆艺蚁衣裔议译诣谊逸遗邑铱颐",yin:"印吟因姻寅尹引殷淫茵荫银阴隐音饮",ying:"婴应影映樱盈硬缨英荧莹萤营蝇赢迎颖鹰",yo:"哟",yong:"佣勇咏庸恿拥永泳涌用痈臃蛹踊雍",you:"优佑又友右尤幼幽忧悠有油游犹由诱邮酉釉铀",yu:"与予于余俞喻域娱宇寓屿峪御愈愉愚榆欲浴淤渔渝狱玉盂禹羽育舆芋虞裕誉语豫迂逾遇郁阈隅雨预驭鱼",yuan:"元冤原员园圆垣怨愿援渊源猿缘苑袁辕远院鸳",yue:"岳悦曰月粤约越跃阅",yun:"云允匀孕晕耘蕴运郧酝陨韵",za:"匝咋杂砸",zai:"仔再哉在宰栽灾载",zan:"咱攒暂赞",zang:"脏葬赃",zao:"凿噪早枣澡灶燥皂糟藻蚤躁造遭",ze:"则择泽责",zei:"贼",zen:"怎",zeng:"增憎赠",zha:"乍喳扎札柞栅榨渣炸眨诈铡闸",zhai:"债宅寨摘斋窄",zhan:"占展崭战斩栈毡沾湛盏瞻站粘绽蘸詹",zhang:"丈仗帐张彰掌杖樟涨漳瘴章胀账长障",zhao:"兆召找招昭沼照爪罩肇赵",zhe:"哲折浙着者蔗蛰辙这遮锗",zhen:"侦帧振斟枕珍甄疹真砧臻诊贞针镇阵震",zheng:"争征怔拯挣政整正狰症睁蒸证郑",zhi:"之侄值制只吱址峙帜志执指挚掷支旨智枝植止殖汁治滞炙痔直知秩稚窒纸织置职肢脂至致芝蜘质趾",zhong:"中仲众忠盅种终肿衷重钟",zhou:"周咒宙州帚昼洲皱粥肘舟诌轴骤",zhu:"主住助嘱拄朱柱株注烛煮猪珠瞩祝竹筑著蛀蛛诛诸贮逐铸驻",zhua:"抓",zhuai:"拽",zhuan:"专撰砖篆赚转",zhuang:"壮妆庄撞桩状装",zhui:"坠缀赘追锥",zhun:"准谆",zhuo:"卓啄拙捉桌浊灼茁酌",zi:"兹咨姿子字孜淄渍滋滓籽紫自资",zong:"宗总棕纵综踪鬃",zou:"奏揍走邹",zu:"卒族祖租组诅足阻",zuan:"纂钻",zui:"嘴最罪醉",zun:"尊遵",zuo:"佐作做坐左座昨琢"};

  // 高频多音字补充读音：保证「重排(chongpai)」「长期(changqi)」「调整(tiaozheng)」「倍率(beilu)」等均可双向命中
  const POLYPHONE_ALTS = {
    重: ["chong"],
    调: ["tiao"],
    长: ["chang"],
    行: ["hang"],
    藏: ["zang"],
    传: ["zhuan"],
    还: ["huan"],
    率: ["lu", "shuai"],
    降: ["xiang"],
    单: ["shan"],
    查: ["zha"],
    省: ["xing"],
    校: ["jiao"],
    差: ["chai"],
    称: ["chen"],
    弹: ["tan"],
    秘: ["bi"],
    露: ["lou"],
    卡: ["qia"],
    模: ["mu"],
    数: ["shuo"],
    读: ["dou"],
    觉: ["jiao"],
    嗯: ["en"],
    绿: ["lu"],
    滤: ["lu"],
    略: ["lue"],
    女: ["nu"],
  };

  // 双向同义词 / 旧称 / 大白话意图词典
  const DEFAULT_SYNONYMS = [
    [
      "向量存储精度",
      "向量精度",
      "存储精度",
      "vector_precision",
      "float16",
      "float32",
      "fp16",
      "fp32",
      "半精度",
      "半精度省流",
      "单精度",
      "标准精度",
      "省内存",
      "省空间",
      "瘦身",
      "低配",
      "低内存",
      "低配云服",
    ],
    [
      "拟人化记忆",
      "拟人化记忆表达",
      "拟人化",
      "模糊记忆",
      "模糊印象",
      "诚实提示",
      "想不起来",
      "细节清晰期",
      "轮廓印象期",
      "memory_humanization",
      "humanization",
    ],
    [
      "记得这个人",
      "人物卡",
      "人物记忆",
      "她记得的人",
      "分量",
      "她心里有杆秤",
      "刻骨",
      "称呼",
      "persona_memory",
      "imprint",
      "person_weight",
      "人物权重",
      "人物分量",
    ],
    [
      "跨群",
      "跨窗口",
      "群聊衔接",
      "群聊衔接到其他群聊",
      "群到群",
      "群聊到私聊",
      "私聊到群聊",
      "串话",
      "防串话",
      "连续对话",
      "话题衔接",
      "cross_window",
      "cross_window_group_to_group_enabled",
      "conversation_memory",
    ],
    [
      "待复核",
      "小黑屋",
      "待审核",
      "隔离",
      "隔离区",
      "隔离批次",
      "pending",
      "quarantine",
      "hide_pending_review",
      "review_status",
    ],
    [
      "旧版记忆迁移",
      "旧版迁移",
      "历史迁移",
      "导入旧库",
      "旧库导入",
      "livingmemory",
      "livingmemory迁移",
      "livingmemory导入",
      "livingmemory_migration",
      "migration",
    ],
    [
      "跨平台身份",
      "跨平台",
      "合并账号",
      "同一人",
      "账号合并",
      "merge_platform_accounts",
    ],
    [
      "嵌入",
      "向量",
      "向量召回",
      "向量搜索",
      "向量缓存",
      "快照缓存",
      "语料预热",
      "embedding",
      "vector",
      "warmup",
      "snapshot",
    ],
    [
      "重排",
      "精排",
      "二阶段排序",
      "重排熔断",
      "rerank",
      "reranker",
    ],
    [
      "检索",
      "检索进阶",
      "召回",
      "记忆召回",
      "相似度",
      "多样性",
      "去冗余",
      "retrieval",
      "recall",
      "mmr",
      "top_k",
    ],
    [
      "记忆摘要",
      "长期记忆总结",
      "总结",
      "摘要",
      "总结模型",
      "摘要模型",
      "备用模型",
      "回退模型",
      "自动消化",
      "积压",
      "memory_summary",
      "summary",
      "provider",
      "fallback",
      "auto_drain",
    ],
    [
      "结构化输出模式",
      "结构化输出",
      "严格schema",
      "强制json",
      "json对象",
      "降级梯队",
      "响应格式",
      "structured_output_mode",
      "json_schema",
      "json_object",
      "response_format",
    ],
    [
      "总结思考强度",
      "思考强度",
      "思考模式",
      "推理思考",
      "智能省流",
      "跟随模型提供商设置",
      "thinking_mode",
      "reasoning_effort",
      "inherit",
      "smart",
      "minimal",
      "medium",
      "high",
    ],
    [
      "写入与伤痕智能门控引擎",
      "写入门控",
      "伤痕门控",
      "显著性门控",
      "记忆反应分类",
      "记忆异步摘要写门控超时",
      "摘要门控超时",
      "后台摘要门控超时",
      "防出戏校验",
      "快速决策",
      "write_gate_engine",
      "write_gate_async_timeout_seconds",
      "summary_narrative_frame",
      "auto_jev",
      "laya",
      "jev",
      "decision",
    ],
    [
      "衰减摘要超时秒数",
      "衰减超时",
      "睡眠归并超时",
      "memory_decay_timeout_seconds",
    ],
    [
      "skill",
      "skills",
      "内置技能",
      "技能指南",
      "记忆管家",
      "memory-steward",
    ],
    [
      "统一画像",
      "用户画像",
      "画像",
      "智能画像",
      "portrait",
      "profile",
    ],
    [
      "记忆断言",
      "断言",
      "断言层",
      "memory_assertions",
      "assertion",
    ],
    [
      "核心记忆",
      "常驻记忆",
      "核心规则",
      "边界",
      "偏好",
      "core_memory",
    ],
    [
      "外观",
      "配色主题",
      "主题",
      "配色",
      "传统色",
      "色板",
      "月白",
      "天缥",
      "打开方式",
      "三维终端",
      "控制台",
      "appearance",
      "theme",
      "palette",
      "ui_style",
    ],
    [
      "多消息窗口无感联想",
      "多消息窗口",
      "多轮无感联想",
      "上下文窗口联想",
      "前几条消息联想",
      "位置无关联想",
      "multi_turn_window_enabled",
      "multi_turn_window",
      "recent_turns",
    ],
    [
      "CSLS 去老记忆霸榜校正",
      "去老记忆霸榜",
      "老记忆霸榜",
      "去Hubness",
      "CSLS去偏",
      "中心化去偏",
      "万能记忆霸榜",
      "csls_hubness_enabled",
      "hubness",
      "csls",
    ],
    [
      "自然语言模糊纠错与画像联动",
      "模糊纠错",
      "自然语言纠错",
      "改记忆",
      "记忆纠错",
      "纠错级联",
      "fuzzy_correction_enabled",
      "memory_companion_correct",
    ],
    [
      "可见性",
      "隐私",
      "权限",
      "权限拓扑",
      "卡片权限",
      "隔离",
      "安全键",
      "范围控制",
      "私聊开关",
      "群聊开关",
      "visibility",
      "acl",
      "scope_control",
    ],
    [
      "陪伴桥接",
      "记忆插件协同",
      "陪伴插件",
      "我会永远陪着你",
      "联动",
      "桥接",
      "日程快速上下文",
      "穿搭快速上下文",
      "情绪连续性",
      "private_companion_bridge",
      "bridge",
      "companion",
    ],
    [
      "外部记忆接口",
      "外部记忆 API",
      "MCP 桥接",
      "Streamable HTTP MCP",
      "Streamable HTTP",
      "MCP",
      "API Key",
      "外部接口",
      "Claude Code",
      "Codex",
      "Cursor",
      "Antigravity",
      "DSH",
      "写入限流",
      "默认每分钟写入上限",
      "请求限流",
      "默认每分钟请求上限",
      "独立回环监听地址",
      "独立回环监听端口",
      "允许非本机地址访问",
      "OpenAPI",
      "Harness 协作规则",
      "AGENTS.md",
      "CLAUDE.md",
      "同步监听状态",
      "密钥管理",
      "external_api",
      "default_write_limit_rpm",
      "mcp",
      "openapi",
      "apikey",
      "bearer",
    ],
    [
      "记忆衰减",
      "自然衰减",
      "遗忘",
      "忘记",
      "忘掉",
      "自然遗忘",
      "遗忘曲线",
      "先淡再忘",
      "褪色",
      "冷归档",
      "maintenance_decay",
      "decay",
    ],
    [
      "维护",
      "清理",
      "备份",
      "导出",
      "导入jsonl",
      "可移植数据",
      "export",
      "睡眠维护",
      "保留天数",
      "wal",
      "wal截断",
      "maintenance",
      "backup",
      "retention",
    ],
    [
      "记忆审计",
      "审计",
      "可回滚记忆审计",
      "回滚",
      "修正建议",
      "maintenance_audit",
      "audit",
      "rollback",
    ],
    [
      "历史聊天导入",
      "历史对话整理导入",
      "聊天记录",
      "历史导入",
      "导入聊天",
      "qq历史",
      "telegram",
      "result.json",
      "分片上传",
      "上传上限",
      "本地直读",
      "max_upload_mb",
      "historical_chat_import",
      "chatimport",
    ],
    [
      "原文语义",
      "原文语义索引",
      "原文索引",
      "source_semantic",
    ],
    [
      "记忆注入",
      "记忆注入包",
      "注入",
      "注入日志",
      "字数上限",
      "预算",
      "memory_injection",
      "injection",
    ],
    [
      "上下文编排",
      "上下文编排进阶",
      "注入编排",
      "分槽",
      "意图上下文",
      "context_orchestration",
      "orchestration",
    ],
    [
      "记忆工具",
      "主动记忆工具",
      "回忆工具",
      "陪伴笔记工具",
      "分量工具",
      "memory_tools",
      "tool",
    ],
    [
      "记忆重建",
      "主动记忆重建",
      "证据导航",
      "多跳",
      "原文批读",
      "memory_reconstruction",
      "reconstruction",
    ],
    [
      "知识图谱",
      "图谱关联",
      "图谱",
      "关系边",
      "一跳扩展",
      "knowledge_graph",
      "graph",
    ],
    [
      "记忆捕获",
      "捕获",
      "记录消息",
      "稳定事实",
      "提议模式",
      "memory_capture",
      "capture",
    ],
    [
      "启动",
      "启动行为",
      "宽限期",
      "延迟启动",
      "后台任务",
      "startup",
      "background_grace_seconds",
    ],
    [
      "性能调优",
      "性能档位",
      "智能自动",
      "省资源",
      "均衡推荐",
      "高性能",
      "慢盘兼容",
      "稳妥兼容",
      "低配机",
      "低配云服",
      "机械硬盘",
      "NAS",
      "卡顿",
      "防爆内存",
      "OOM",
      "cgroup",
      "performance",
      "eco",
      "balanced",
      "turbo",
      "compat",
    ],
    [
      "记忆星图性能档位",
      "星图性能",
      "星图档位",
      "星海点数上限",
      "星团数量上限",
      "核心关系网节点上限",
      "完整关系网节点上限",
      "关系网节点上限",
      "星图缓存有效期",
      "星图后台预热",
      "atlas.perf_tier",
      "max_vector_points",
      "max_clusters",
      "core_graph_max_nodes",
      "full_graph_max_nodes",
      "cache_ttl_seconds",
      "background_prewarm_enabled",
    ],
    [
      "数据库引擎",
      "数据库页缓存",
      "页缓存",
      "内存映射",
      "并发读连接池",
      "读连接池",
      "连接池",
      "连库",
      "连库数",
      "数据库连接",
      "落盘同步",
      "同步策略",
      "sqlite_cache_size_mb",
      "sqlite_mmap_size_mb",
      "sqlite_read_pool_size",
      "sqlite_synchronous",
      "cache_size",
      "mmap",
      "synchronous",
    ],
    [
      "全局配置",
      "模块配置",
      "插件配置",
      "设置",
      "参数设置",
      "config",
    ],
    [
      "数据库体检",
      "一键瘦身",
      "数据库瘦身",
      "无损瘦身",
      "深度压缩",
      "深度整理压缩",
      "全量压缩",
      "释放空间",
      "压缩",
      "体检",
      "瘦身",
      "空闲页",
      "VACUUM",
      "vacuum",
      "freelist",
      "db_health",
      "db_optimize",
    ],
    [
      "自动备份",
      "滚动备份管理",
      "滚动备份",
      "滚动备份空间配额",
      "备份空间配额",
      "空间配额",
      "备份配额",
      "配额",
      "备份上限",
      "备份总容量上限",
      "备份容量上限",
      "容量上限",
      "保留天数",
      "滚动备份保留天数",
      "备份保留天数",
      "每日自动备份",
      "每日自动滚动备份",
      "自动备份保存目录",
      "备份路径",
      "备份目录",
      "自定义备份路径",
      "备份保存路径",
      "版本备份",
      "版本快照",
      "快照备份",
      "备份管理",
      "立即备份",
      "迁移前备份",
      "备份校验",
      "backup_max_total_mb",
      "backup_dir",
      "backup_retention_days",
      "daily_backup_enabled",
      "backup",
      "backups",
      "snapshot",
    ],
    [
      "语义召回门控",
      "召回门控",
      "语义门控",
      "闲聊跳过",
      "短消息跳过",
      "寒暄",
      "寒暄跳过",
      "Laya 门控",
      "Laya",
      "省 token 跳过",
      "recall_gate",
      "laya_only",
      "rules_only",
    ],
    [
      "私聊画像敏感度",
      "放宽画像",
      "放宽画像敏感度",
      "画像敏感度放宽",
      "过敏",
      "过敏不能记",
      "医疗",
      "地址",
      "行程",
      "portrait_allow_owner_sensitivity_override",
    ],
    [
      "星图默认设置",
      "默认显示设置",
      "星图启动默认",
      "星图14项默认设置",
      "星图默认配色",
      "星云底雾",
      "自动旋转",
      "连线密度",
      "星光亮度",
      "聚类标签",
      "背景深空",
      "atlas_defaults",
    ],
    [
      "合并历史来源",
      "合并空来源",
      "清理空来源",
      "幽灵人物",
      "幽灵人物清理",
      "归并旧版来源",
      "未归属历史记录",
      "self来源",
      "merge_legacy_bots",
    ],
    [
      "深色模式",
      "浅色模式",
      "深浅色切换",
      "暗黑模式",
      "护眼浅色",
      "夜间模式",
      "日间模式",
      "dark_mode",
      "light_mode",
    ],
    [
      "记忆星图",
      "星图",
      "星图性能",
      "星图性能档位",
      "星图画质",
      "星图高级",
      "渲染档位",
      "星云光晕",
      "语义星海",
      "脉络图谱",
      "记忆明信片",
      "atlas",
      "perf_tier",
    ],
    [
      "召回显微镜",
      "记忆显微镜",
      "分路瀑布图",
      "瀑布图",
      "分数拆解",
      "召回追踪",
      "召回分数",
      "评分拆解",
      "microscope",
      "waterfall",
      "recall_trace",
    ],
    [
      "用原文重新总结",
      "原文重新总结",
      "重新总结",
      "单条重总结",
      "版本回滚",
      "resummarize",
    ],
    [
      "重生成对账",
      "检查点对账",
      "重新生成",
      "对话回滚对账",
      "checkpoint",
      "reconcile",
    ],
    [
      "提示词模板",
      "提示词模板管理",
      "提示词编辑",
      "记忆批量操作",
      "批量操作",
      "批量归档",
      "批量删除",
      "外观工坊",
      "界面密度",
      "紧凑密度",
      "舒展密度",
      "紧凑模式",
      "自定义 CSS",
      "主题导入导出",
      "prompt_overrides",
      "appearance_studio",
    ],
    [
      "影子索引",
      "影子索引重建",
      "影子重建",
      "模型指纹",
      "Embedding 模型指纹",
      "向量重建",
      "换模型",
      "同维换模型",
      "同维度换模型",
      "断点续建",
      "原子切换",
      "索引版本",
      "shadow",
      "shadow_embedding",
      "fingerprint",
      "model_fingerprint_mismatch",
    ],
    [
      "主动消息修复",
      "主动消息身份",
      "unknown修复",
      "unknown记忆",
      "无损修复",
      "身份归属修复",
      "合成会话修复",
      "一键回滚",
      "proactive",
      "unknown",
      "repair_proactive_identity",
      "repair-proactive-identity",
    ],
    [
      "孤儿记忆",
      "global记忆",
      "全局记忆",
      "认领记忆",
      "一键认领",
      "撤销认领",
      "livingmemory认领",
      "livingmemory-orphans",
    ],
    [
      "总结思考强度",
      "思考模式",
      "低思考",
      "低档思考",
      "省流思考",
      "关闭思考",
      "推理思考",
      "思考强度",
      "reasoning",
      "reasoning_effort",
      "thinking_mode",
    ],
    [
      "群聊合批",
      "批量总结",
      "合批等待",
      "静默合批",
      "动态合批",
      "活跃群合批",
      "活跃群静默合批",
      "合批最长等待",
      "防碎裂总结",
      "group_coalesce",
      "group_coalesce_quiet_seconds",
      "group_coalesce_max_wait_seconds",
      "私聊合批",
      "连发气泡合批",
      "private_coalesce_quiet_seconds",
    ],
    [
      "主题分段",
      "话题分段",
      "话题切分",
      "穿插话题拆分",
      "topic_segments",
      "topic_segmentation_enabled",
    ],
  ];

  let charPinyinMap = null;

  function ensurePinyinMap() {
    if (charPinyinMap) return charPinyinMap;
    const map = Object.create(null);
    const syllables = Object.keys(PINYIN_BY_SYLLABLE);
    for (let i = 0; i < syllables.length; i += 1) {
      const syl = syllables[i];
      const chars = PINYIN_BY_SYLLABLE[syl];
      for (let j = 0; j < chars.length; j += 1) {
        map[chars[j]] = syl;
      }
    }
    charPinyinMap = map;
    return map;
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isCjkChar(ch) {
    const code = ch.charCodeAt(0);
    return code >= 0x4e00 && code <= 0x9fff;
  }

  function hasCjk(text) {
    return /[\u4e00-\u9fff]/.test(text);
  }

  function normalize(text) {
    return String(text ?? "")
      .toLowerCase()
      .replace(/[\u3000\s]+/g, " ")
      .trim();
  }

  function compactText(text) {
    return normalize(text).replace(/[\s_\-./:：·•、，,。！？!?「」『』（）()【】[\]《》〈〉"'`~]+/g, "");
  }

  function splitKeyWords(text) {
    return normalize(text)
      .replace(/[_\-./]+/g, " ")
      .replace(/[^a-z0-9\u4e00-\u9fff ]+/g, " ")
      .split(/\s+/)
      .filter(Boolean);
  }

  function extractCjkChunks(text) {
    const matches = String(text ?? "").match(/[\u4e00-\u9fff]+/g);
    return matches ? matches : [];
  }

  function bigrams(text) {
    const set = new Set();
    const chunks = extractCjkChunks(text);
    for (let i = 0; i < chunks.length; i += 1) {
      const chunk = chunks[i];
      for (let j = 0; j + 1 < chunk.length; j += 1) {
        set.add(chunk.slice(j, j + 2));
      }
    }
    return set;
  }

  function charReadings(ch) {
    const map = ensurePinyinMap();
    const primary = map[ch];
    if (!primary) return null;
    const alts = POLYPHONE_ALTS[ch];
    if (!alts) return [primary];
    const out = [primary];
    for (let i = 0; i < alts.length; i += 1) {
      if (out.indexOf(alts[i]) < 0) out.push(alts[i]);
    }
    return out;
  }

  function makePinyinVariant(syls) {
    const starts = new Set();
    const ends = new Set();
    let offset = 0;
    for (let i = 0; i < syls.length; i += 1) {
      starts.add(offset);
      offset += syls[i].length;
      ends.add(offset);
    }
    return {
      text: syls.join(""),
      syls: syls.slice(),
      starts,
      ends,
    };
  }

  function toPinyin(text) {
    const src = String(text ?? "");
    const primarySyls = [];
    const altSyls = [];
    const charSpans = []; // 仅记录有拼音/字母数字的字符索引，便于将拼音命中反标回原文
    let hasAlt = false;

    for (let i = 0; i < src.length; i += 1) {
      const ch = src[i];
      if (isCjkChar(ch)) {
        const readings = charReadings(ch);
        if (readings && readings.length) {
          primarySyls.push(readings[0]);
          const second = readings.length > 1 ? readings[1] : readings[0];
          altSyls.push(second);
          if (readings.length > 1) hasAlt = true;
          charSpans.push({ index: i, char: ch, syl: readings[0], alt: second, readings });
        }
      } else if (/[a-zA-Z0-9]/.test(ch)) {
        const lower = ch.toLowerCase();
        primarySyls.push(lower);
        altSyls.push(lower);
        charSpans.push({ index: i, char: ch, syl: lower, alt: lower, readings: [lower] });
      }
    }

    const fullVariants = [];
    const fullSeen = new Set();
    const initialsList = [];
    const initSeen = new Set();

    const addVariant = (syls) => {
      if (!syls.length) return;
      const v = makePinyinVariant(syls);
      if (v.text && !fullSeen.has(v.text)) {
        fullSeen.add(v.text);
        fullVariants.push(v);
      }
      const ini = syls.map((s) => s[0] || "").join("");
      if (ini && !initSeen.has(ini)) {
        initSeen.add(ini);
        initialsList.push(ini);
      }
    };

    addVariant(primarySyls);

    if (hasAlt) {
      addVariant(altSyls);
      // 逐字单替换前 3 个多音字的全部备选读音，覆盖混合短语及三音字（如「率」lv/lu/shuai）
      let swapped = 0;
      for (let i = 0; i < charSpans.length && swapped < 3; i += 1) {
        const readings = charSpans[i].readings || [charSpans[i].syl];
        if (readings.length > 1) {
          swapped += 1;
          for (let r = 1; r < readings.length; r += 1) {
            const variant = primarySyls.slice();
            variant[i] = readings[r];
            addVariant(variant);
          }
        }
      }
    }

    const full = fullVariants.length ? fullVariants[0].text : "";
    const initials = initialsList.length ? initialsList[0] : "";
    const fulls = fullVariants.map((v) => v.text);

    return {
      full,
      initials,
      fulls,
      fullVariants,
      initialsList,
      charSpans,
      source: src,
    };
  }

  function mapInitialSpanToSource(pyInfo, startPos, len) {
    if (!pyInfo || !pyInfo.charSpans || !pyInfo.charSpans.length) return "";
    const endPos = startPos + len - 1;
    if (startPos < 0 || endPos >= pyInfo.charSpans.length) return "";
    const fromIdx = pyInfo.charSpans[startPos].index;
    const toIdx = pyInfo.charSpans[endPos].index + 1;
    return pyInfo.source.slice(fromIdx, toIdx);
  }

  function mapInitialPositionsToTerms(pyInfo, positions, termsOut) {
    if (!pyInfo || !pyInfo.charSpans || !Array.isArray(positions) || !positions.length) return;
    let runStart = positions[0];
    let runPrev = positions[0];
    for (let i = 1; i <= positions.length; i += 1) {
      const pos = positions[i];
      if (i < positions.length && pos === runPrev + 1) {
        runPrev = pos;
        continue;
      }
      const span = mapInitialSpanToSource(pyInfo, runStart, runPrev - runStart + 1);
      if (span) termsOut.add(span);
      if (i < positions.length) {
        runStart = pos;
        runPrev = pos;
      }
    }
  }

  function mapFullPinyinSpanToSource(pyInfo, variantOrSyls, startCharPos, len) {
    if (!pyInfo || !pyInfo.charSpans || !pyInfo.charSpans.length) return "";
    const syls = Array.isArray(variantOrSyls)
      ? variantOrSyls
      : variantOrSyls && Array.isArray(variantOrSyls.syls)
      ? variantOrSyls.syls
      : null;
    const targetEnd = startCharPos + len;
    let cursor = 0;
    let firstIdx = -1;
    let lastIdx = -1;
    for (let i = 0; i < pyInfo.charSpans.length; i += 1) {
      const span = pyInfo.charSpans[i];
      const syl = syls && syls[i] !== undefined ? syls[i] : span.syl;
      const next = cursor + syl.length;
      if (next > startCharPos && cursor < targetEnd) {
        if (firstIdx < 0) firstIdx = span.index;
        lastIdx = span.index + 1;
      }
      cursor = next;
    }
    return firstIdx >= 0 && lastIdx > firstIdx ? pyInfo.source.slice(firstIdx, lastIdx) : "";
  }

  // 有界 Damerau-Levenshtein 距离（一维滚动数组零分配 + 字符频次快速剪枝）
  function editDistance(a, b, maxDist) {
    const limit = maxDist === undefined ? 1 : maxDist;
    const la = a.length;
    const lb = b.length;
    if (Math.abs(la - lb) > limit) return limit + 1;
    if (a === b) return 0;
    if (!la) return lb;
    if (!lb) return la;

    // 快速公共字符下界剪枝：最多允许 limit 次差异
    let missing = 0;
    for (let i = 0; i < la; i += 1) {
      if (b.indexOf(a[i]) < 0) {
        missing += 1;
        if (missing > limit) return limit + 1;
      }
    }

    let prevPrev = new Int16Array(lb + 1);
    let prev = new Int16Array(lb + 1);
    let curr = new Int16Array(lb + 1);
    for (let j = 0; j <= lb; j += 1) prev[j] = j;

    for (let i = 1; i <= la; i += 1) {
      curr[0] = i;
      let rowMin = i;
      const ai = a.charCodeAt(i - 1);
      const aPrev = i > 1 ? a.charCodeAt(i - 2) : -1;
      for (let j = 1; j <= lb; j += 1) {
        const bj = b.charCodeAt(j - 1);
        const cost = ai === bj ? 0 : 1;
        let val = prev[j] + 1;
        const ins = curr[j - 1] + 1;
        const sub = prev[j - 1] + cost;
        if (ins < val) val = ins;
        if (sub < val) val = sub;
        if (i > 1 && j > 1 && ai === b.charCodeAt(j - 2) && aPrev === bj) {
          const trans = prevPrev[j - 2] + 1;
          if (trans < val) val = trans;
        }
        curr[j] = val;
        if (val < rowMin) rowMin = val;
      }
      if (rowMin > limit) return limit + 1;
      const tmp = prevPrev;
      prevPrev = prev;
      prev = curr;
      curr = tmp;
    }
    return prev[lb];
  }

  function findFuzzySubstring(query, target, maxDist) {
    if (!query || !target) return null;
    const qLen = query.length;
    if (target.length < Math.max(2, qLen - maxDist)) return null;
    const exactPos = target.indexOf(query);
    if (exactPos >= 0) return { dist: 0, slice: query, start: exactPos, len: qLen };

    // 整串快速字符存在性预筛：至少应有 qLen - maxDist 个查询字符出现在 target 中
    let present = 0;
    for (let i = 0; i < qLen; i += 1) {
      if (target.indexOf(query[i]) >= 0) present += 1;
    }
    if (present < qLen - maxDist) return null;

    let bestDist = maxDist + 1;
    let bestSlice = "";
    let bestStart = -1;
    const minWin = Math.max(2, qLen - maxDist);
    const maxWin = Math.min(target.length, qLen + maxDist);
    for (let win = minWin; win <= maxWin; win += 1) {
      for (let start = 0; start + win <= target.length; start += 1) {
        const sub = target.slice(start, start + win);
        const d = editDistance(query, sub, maxDist);
        if (d < bestDist) {
          bestDist = d;
          bestSlice = sub;
          bestStart = start;
          if (d === 0) return { dist: 0, slice: bestSlice, start: bestStart, len: bestSlice.length };
        }
      }
    }
    return bestDist <= maxDist ? { dist: bestDist, slice: bestSlice, start: bestStart, len: bestSlice.length } : null;
  }

  function findSyllableAlignedFuzzyPinyin(query, pyInfo, maxDist) {
    if (!query || !pyInfo || !Array.isArray(pyInfo.fullVariants) || !pyInfo.fullVariants.length) return null;
    const qLen = query.length;
    let best = null;
    for (let vIdx = 0; vIdx < pyInfo.fullVariants.length; vIdx += 1) {
      const variant = pyInfo.fullVariants[vIdx];
      const target = variant.text;
      if (!target || target.length < Math.max(2, qLen - maxDist)) continue;
      let present = 0;
      for (let i = 0; i < qLen; i += 1) {
        if (target.indexOf(query[i]) >= 0) present += 1;
      }
      if (present < qLen - maxDist) continue;
      const minWin = Math.max(2, qLen - maxDist);
      const maxWin = Math.min(target.length, qLen + maxDist);
      variant.starts.forEach((start) => {
        for (let win = minWin; win <= maxWin; win += 1) {
          const end = start + win;
          if (end > target.length || !variant.ends.has(end)) continue;
          const sub = target.slice(start, end);
          const d = editDistance(query, sub, maxDist);
          if (d <= maxDist && (!best || d < best.dist)) {
            best = { dist: d, slice: sub, start, len: win, variant };
          }
        }
      });
      if (best && best.dist === 0) break;
    }
    return best;
  }

  function tightSubsequence(query, target, options) {
    if (!query || !target || query.length > target.length) return null;
    const opts = options || {};
    const qLen = query.length;
    const maxExtra = Number.isFinite(opts.maxExtra) ? opts.maxExtra : 2;
    const maxGap = Number.isFinite(opts.maxGap) ? opts.maxGap : 2;
    const minRatio = Number.isFinite(opts.minRatio) ? opts.minRatio : 0.6;
    const maxSpan = qLen + maxExtra;

    let best = null;
    for (let startIdx = 0; startIdx <= target.length - qLen; startIdx += 1) {
      if (target[startIdx] !== query[0]) continue;
      let qi = 1;
      let prevPos = startIdx;
      let worstGap = 0;
      const positions = [startIdx];
      const hits = [target[startIdx]];
      for (let ti = startIdx + 1; ti < target.length && qi < qLen; ti += 1) {
        if (ti - startIdx + 1 > maxSpan) break;
        if (target[ti] === query[qi]) {
          const gap = ti - prevPos - 1;
          if (gap > maxGap) break;
          if (gap > worstGap) worstGap = gap;
          prevPos = ti;
          positions.push(ti);
          hits.push(target[ti]);
          qi += 1;
        }
      }
      if (qi !== qLen) continue;
      const span = prevPos - startIdx + 1;
      const ratio = qLen / span;
      if (span > maxSpan || ratio < minRatio) continue;
      if (!best || span < best.span || (span === best.span && worstGap < best.maxGap)) {
        best = { first: startIdx, last: prevPos, span, maxGap: worstGap, ratio, chars: hits, positions };
        if (span === qLen) break;
      }
    }
    return best;
  }

  function buildSynonymIndex(extraGroups) {
    const groups = DEFAULT_SYNONYMS.concat(Array.isArray(extraGroups) ? extraGroups : []);
    const entries = [];
    const byCompact = new Map();

    for (let g = 0; g < groups.length; g += 1) {
      const rawGroup = groups[g];
      if (!Array.isArray(rawGroup) || rawGroup.length < 2) continue;
      const clean = [];
      const seen = new Set();
      for (let i = 0; i < rawGroup.length; i += 1) {
        const raw = String(rawGroup[i] || "").trim();
        const cmp = compactText(raw);
        if (!cmp || seen.has(cmp)) continue;
        seen.add(cmp);
        clean.push({ raw, norm: normalize(raw), compact: cmp, isCjk: hasCjk(raw), py: toPinyin(raw) });
      }
      if (clean.length < 2) continue;
      const groupObj = { terms: clean };
      entries.push(groupObj);
      for (let i = 0; i < clean.length; i += 1) {
        const key = clean[i].compact;
        const list = byCompact.get(key) || [];
        list.push({ group: groupObj, cue: clean[i] });
        byCompact.set(key, list);
      }
    }

    return { groups: entries, byCompact };
  }

  function expandQuerySynonyms(synIndex, rawToken, options) {
    const qCompact = compactText(rawToken);
    if (!qCompact || qCompact.length < 2) return [];
    const opts = options || {};
    const isMultiToken = Boolean(opts.isMultiToken);
    const minIncludeRatio = isMultiToken ? 0.75 : 0.5;
    const matchedGroups = [];
    const seenGroup = new Set();
    const isAscii = /^[a-z0-9]+$/.test(qCompact);

    // 1) 精确命中同义词表
    const direct = synIndex.byCompact.get(qCompact);
    if (direct) {
      for (let i = 0; i < direct.length; i += 1) {
        if (!seenGroup.has(direct[i].group)) {
          seenGroup.add(direct[i].group);
          matchedGroups.push({ group: direct[i].group, cue: direct[i].cue.raw, strength: 1 });
        }
      }
    }

    // 2) 前缀 / 中文意群子串 / 拼音命中同义词表
    for (let g = 0; g < synIndex.groups.length; g += 1) {
      const grp = synIndex.groups[g];
      if (seenGroup.has(grp)) continue;
      for (let i = 0; i < grp.terms.length; i += 1) {
        const t = grp.terms[i];
        let matched = false;
        let strength = 0.85;
        if (t.compact.length >= 2 && qCompact.length >= 2) {
          if (t.compact.startsWith(qCompact) && (t.isCjk || qCompact.length >= 3)) {
            matched = true;
            strength = 0.92;
          } else if (
            qCompact.includes(t.compact) &&
            t.compact.length >= (t.isCjk ? 2 : 4) &&
            t.compact.length / qCompact.length >= minIncludeRatio
          ) {
            matched = true;
            strength = 0.86;
          } else if (t.isCjk && qCompact.length >= 2 && t.compact.includes(qCompact)) {
            matched = true;
            strength = 0.84;
          } else if (isAscii && qCompact.length >= 3 && t.isCjk) {
            if (
              t.py.initialsList.some((ini) => ini === qCompact || (qCompact.length >= 3 && ini.startsWith(qCompact))) ||
              t.py.fulls.some((pf) => pf === qCompact || (qCompact.length >= 4 && pf.startsWith(qCompact)))
            ) {
              matched = true;
              strength = 0.82;
            }
          } else if (t.isCjk && qCompact.length >= 3 && Math.abs(t.compact.length - qCompact.length) <= 1) {
            // 同义词 1 字错字容错（如「向良精度」→「向量精度」→「向量存储精度」）
            if (editDistance(qCompact, t.compact, 1) <= 1) {
              matched = true;
              strength = 0.76;
            }
          }
        }
        if (matched) {
          seenGroup.add(grp);
          matchedGroups.push({ group: grp, cue: t.raw, strength });
          break;
        }
      }
    }

    const expansions = [];
    const seenTerm = new Set([qCompact]);
    for (let i = 0; i < matchedGroups.length; i += 1) {
      const mg = matchedGroups[i];
      for (let j = 0; j < mg.group.terms.length; j += 1) {
        const t = mg.group.terms[j];
        if (seenTerm.has(t.compact)) continue;
        seenTerm.add(t.compact);
        expansions.push({ term: t, cue: mg.cue, strength: mg.strength });
      }
    }
    return expansions;
  }

  function prepare(items, options) {
    const opts = options || {};
    const getTitle = opts.getTitle || ((item) => item && item.title);
    const getDesc = opts.getDesc || ((item) => item && item.desc);
    const getKey = opts.getKey || ((item) => item && item.key);
    const getGroup = opts.getGroup || ((item) => item && item.group);
    const getAliases = opts.getAliases || ((item) => (item && item.aliases) || []);
    const getPriority = opts.getPriority || ((item) => (item && item.priority) || 0);

    const list = Array.isArray(items) ? items : [];
    const compiled = new Array(list.length);
    const pinyinByText = new Map();
    const getPinyin = (text) => {
      let pinyin = pinyinByText.get(text);
      if (!pinyin) {
        pinyin = toPinyin(text);
        pinyinByText.set(text, pinyin);
      }
      return pinyin;
    };

    for (let i = 0; i < list.length; i += 1) {
      const item = list[i];
      const title = String(getTitle(item) ?? "");
      const desc = String(getDesc(item) ?? "");
      const key = String(getKey(item) ?? "");
      const group = String(getGroup(item) ?? "");
      const rawAliases = getAliases(item);
      const aliasArr = Array.isArray(rawAliases) ? rawAliases : [];

      const aliases = [];
      for (let j = 0; j < aliasArr.length; j += 1) {
        const raw = String(aliasArr[j] ?? "").trim();
        if (!raw) continue;
        aliases.push({
          raw,
          norm: normalize(raw),
          compact: compactText(raw),
          py: getPinyin(raw),
          bigrams: bigrams(raw),
        });
      }

      const titleNorm = normalize(title);
      const titleCompact = compactText(title);
      const groupNorm = normalize(group);
      const groupCompact = compactText(group);
      const keyNorm = normalize(key);
      const keyCompact = compactText(key);
      const keyWords = splitKeyWords(key);
      const descNorm = normalize(desc);
      const descCompact = compactText(desc);

      const titlePy = getPinyin(title);
      const groupPy = getPinyin(group);
      const combinedPy = getPinyin(group + " " + title);

      const titleBigrams = bigrams(title);
      const groupBigrams = bigrams(group);
      const descBigrams = bigrams(desc);

      compiled[i] = {
        index: i,
        item,
        priority: Number(getPriority(item)) || 0,
        title,
        titleNorm,
        titleCompact,
        group,
        groupNorm,
        groupCompact,
        key,
        keyNorm,
        keyCompact,
        keyWords,
        desc,
        descNorm,
        descCompact,
        aliases,
        titlePy,
        groupPy,
        combinedPy,
        titleBigrams,
        groupBigrams,
        descBigrams,
      };
    }

    return {
      entries: compiled,
      synIndex: buildSynonymIndex(opts.synonyms),
    };
  }

  function scoreDirectLayer(entry, qNorm, qCompact, termsOut) {
    if (!qNorm || !qCompact) return { score: 0, hit: false };
    let score = 0;
    let titleHit = false;
    let groupHit = false;
    let bestHit = false;

    if (entry.titleNorm === qNorm || entry.titleCompact === qCompact) {
      score = Math.max(score, 1200);
      termsOut.add(entry.title);
      titleHit = true;
      bestHit = true;
    } else if (entry.keyNorm === qNorm || (qCompact.length >= 4 && entry.keyCompact === qCompact)) {
      score = Math.max(score, 1150);
      termsOut.add(entry.key);
      bestHit = true;
    } else if (entry.titleNorm.startsWith(qNorm) || entry.titleCompact.startsWith(qCompact)) {
      score = Math.max(score, 860 + Math.round((qCompact.length / Math.max(1, entry.titleCompact.length)) * 80));
      termsOut.add(qNorm);
      titleHit = true;
      bestHit = true;
    } else if (
      entry.keyNorm.startsWith(qNorm) ||
      (qCompact.length >= 4 && entry.keyCompact.startsWith(qCompact)) ||
      entry.keyWords.some((w) => w === qCompact || (qCompact.length >= 3 && w.startsWith(qCompact)))
    ) {
      score = Math.max(score, 820);
      termsOut.add(qNorm);
      bestHit = true;
    } else if (entry.titleNorm.includes(qNorm) || (qCompact.length >= 2 && entry.titleCompact.includes(qCompact))) {
      score = Math.max(score, 680 + Math.round((qCompact.length / Math.max(1, entry.titleCompact.length)) * 90));
      termsOut.add(qNorm);
      titleHit = true;
      bestHit = true;
    } else if (entry.keyNorm.includes(qNorm) || (qCompact.length >= 4 && entry.keyCompact.includes(qCompact))) {
      score = Math.max(score, 610);
      termsOut.add(qNorm);
      bestHit = true;
    }

    if (entry.groupNorm === qNorm || entry.groupCompact === qCompact) {
      score = Math.max(score, 740);
      termsOut.add(entry.group);
      groupHit = true;
      bestHit = true;
    } else if (entry.groupNorm.startsWith(qNorm) || entry.groupCompact.startsWith(qCompact)) {
      score = Math.max(score, 540);
      termsOut.add(qNorm);
      groupHit = true;
      bestHit = true;
    } else if (entry.groupNorm.includes(qNorm) || (qCompact.length >= 2 && entry.groupCompact.includes(qCompact))) {
      score = Math.max(score, 430);
      termsOut.add(qNorm);
      groupHit = true;
      bestHit = true;
    }

    if (titleHit && groupHit) {
      score += 90;
    }

    for (let i = 0; i < entry.aliases.length; i += 1) {
      const a = entry.aliases[i];
      if (a.compact === qCompact) {
        score = Math.max(score, 940);
        termsOut.add(qNorm);
        bestHit = true;
      } else if (a.compact.startsWith(qCompact) && qCompact.length >= 3) {
        score = Math.max(score, 680);
        termsOut.add(qNorm);
        bestHit = true;
      } else if (a.compact.includes(qCompact) && (hasCjk(qCompact) ? qCompact.length >= 2 : qCompact.length >= 4)) {
        score = Math.max(score, 520);
        termsOut.add(qNorm);
        bestHit = true;
      }
    }

    if (entry.descNorm.includes(qNorm) || (qCompact.length >= 3 && entry.descCompact.includes(qCompact))) {
      score = Math.max(score, 320);
      termsOut.add(qNorm);
      bestHit = true;
    }

    return { score, hit: bestHit };
  }

  function scoreBigramLayer(entry, qCompact, termsOut) {
    const qBigrams = bigrams(qCompact);
    if (!qBigrams.size) return 0;

    let titleHits = 0;
    let groupHits = 0;
    let aliasHits = 0;
    let descHits = 0;
    const matched = [];

    qBigrams.forEach((bg) => {
      let any = false;
      if (entry.titleBigrams.has(bg)) {
        titleHits += 1;
        any = true;
      }
      if (entry.groupBigrams.has(bg)) {
        groupHits += 1;
        any = true;
      }
      for (let i = 0; i < entry.aliases.length; i += 1) {
        if (entry.aliases[i].bigrams.has(bg)) {
          aliasHits += 1;
          any = true;
          break;
        }
      }
      if (entry.descBigrams.has(bg)) {
        descHits += 1;
        any = true;
      }
      if (any) matched.push(bg);
    });

    if (!matched.length) return 0;
    const coverage = matched.length / qBigrams.size;
    const strongHits = Math.max(titleHits, groupHits, aliasHits);

    if (coverage < 0.45 && strongHits < 2) return 0;

    for (let i = 0; i < matched.length; i += 1) termsOut.add(matched[i]);
    const weighted =
      (titleHits * 1.4 + aliasHits * 1.15 + groupHits * 1.0 + descHits * 0.55) /
      Math.max(1, qBigrams.size);
    return Math.round(170 + Math.min(260, weighted * 220 + coverage * 70));
  }

  function scoreSynonymLayer(entry, expansions, termsOut) {
    if (!expansions || !expansions.length) return null;
    let bestScore = 0;
    let bestCue = "";
    const matchedTargets = [];

    for (let i = 0; i < expansions.length; i += 1) {
      const exp = expansions[i];
      const t = exp.term;
      let s = 0;
      if (entry.titleCompact === t.compact || entry.keyCompact === t.compact) {
        s = 560;
        matchedTargets.push(t.raw);
      } else if (entry.titleCompact.includes(t.compact) || entry.keyCompact.includes(t.compact)) {
        s = 490;
        matchedTargets.push(t.raw);
      } else if (entry.aliases.some((a) => a.compact === t.compact || a.compact.includes(t.compact))) {
        s = 470;
        matchedTargets.push(t.raw);
      } else if (entry.groupCompact === t.compact || entry.groupCompact.includes(t.compact)) {
        s = 370;
        matchedTargets.push(t.raw);
      } else if (t.compact.length >= 2 && entry.descCompact.includes(t.compact)) {
        s = 270;
        matchedTargets.push(t.raw);
      }
      s = Math.round(s * exp.strength);
      if (s > bestScore) {
        bestScore = s;
        bestCue = exp.cue;
      }
    }

    if (bestScore <= 0) return null;
    for (let i = 0; i < matchedTargets.length; i += 1) termsOut.add(matchedTargets[i]);
    return { score: bestScore, cue: bestCue };
  }

  function matchSinglePinyin(pyInfo, qAscii, baseScore, termsOut) {
    if (!pyInfo || !pyInfo.full) return 0;
    let best = 0;

    // 1) 首字母精确 / 前缀 / 子串
    for (let i = 0; i < pyInfo.initialsList.length; i += 1) {
      const ini = pyInfo.initialsList[i];
      if (!ini) continue;
      if (ini === qAscii) {
        best = Math.max(best, baseScore + 150);
        const span = mapInitialSpanToSource(pyInfo, 0, ini.length);
        if (span) termsOut.add(span);
      } else if (ini.startsWith(qAscii)) {
        best = Math.max(best, baseScore + 85);
        const span = mapInitialSpanToSource(pyInfo, 0, qAscii.length);
        if (span) termsOut.add(span);
      } else if (qAscii.length >= 2) {
        const pos = ini.indexOf(qAscii);
        if (pos >= 0) {
          best = Math.max(best, baseScore + 30);
          const span = mapInitialSpanToSource(pyInfo, pos, qAscii.length);
          if (span) termsOut.add(span);
        } else if (qAscii.length >= 3 && qAscii.length <= 8) {
          // 紧缩首字母子序列（如 xljd -> xlccjd「向量存储精度」；严格限制最大跳字跨度避免跨 7 字拉丝误命）
          const sub = tightSubsequence(qAscii, ini, {
            maxExtra: Math.min(2, qAscii.length - 2),
            maxGap: 2,
            minRatio: 0.65,
          });
          if (sub) {
            best = Math.max(best, Math.round(baseScore - 20 + sub.ratio * 45));
            mapInitialPositionsToTerms(pyInfo, sub.positions, termsOut);
          }
        }
      }
    }

    // 2) 全拼精确 / 前缀 / 子串（每个多音变体携带独立音节表，彻底消除多音字偏移错位）
    const variants =
      Array.isArray(pyInfo.fullVariants) && pyInfo.fullVariants.length
        ? pyInfo.fullVariants
        : (pyInfo.fulls || []).map((text) => ({ text, syls: null }));
    for (let i = 0; i < variants.length; i += 1) {
      const variant = variants[i];
      const full = variant.text;
      if (!full) continue;
      if (full === qAscii) {
        best = Math.max(best, baseScore + 170);
        if (pyInfo.source) termsOut.add(pyInfo.source);
      } else if (qAscii.length >= 2 && full.startsWith(qAscii)) {
        best = Math.max(best, baseScore + 95);
        const span = mapFullPinyinSpanToSource(pyInfo, variant, 0, qAscii.length);
        if (span) termsOut.add(span);
      } else if (qAscii.length >= 3) {
        const pos = full.indexOf(qAscii);
        if (pos >= 0) {
          best = Math.max(best, baseScore + 40);
          const span = mapFullPinyinSpanToSource(pyInfo, variant, pos, qAscii.length);
          if (span) termsOut.add(span);
        }
      }
    }

    return best;
  }

  function scorePinyinLayer(entry, qCompact, termsOut) {
    if (!/^[a-z]{2,}$/.test(qCompact)) return 0;
    let score = 0;
    score = Math.max(score, matchSinglePinyin(entry.titlePy, qCompact, 420, termsOut));
    score = Math.max(score, matchSinglePinyin(entry.groupPy, qCompact, 340, termsOut));
    score = Math.max(score, matchSinglePinyin(entry.combinedPy, qCompact, 360, termsOut));
    for (let i = 0; i < entry.aliases.length; i += 1) {
      score = Math.max(score, matchSinglePinyin(entry.aliases[i].py, qCompact, 350, termsOut));
    }
    return score;
  }

  function scoreFuzzyLayer(entry, qCompact, termsOut) {
    const qLen = qCompact.length;
    if (qLen < 2) return 0;
    const isCjkQuery = hasCjk(qCompact);
    const isAsciiQuery = /^[a-z0-9]+$/.test(qCompact);
    let score = 0;

    // 1) Damerau-Levenshtein 1 字容错（英文单词 / 拼音全拼均支持 1 字错字）
    if ((isCjkQuery && qLen >= 3) || (isAsciiQuery && qLen >= 4)) {
      const maxDist = 1;
      const titleFuzzy = findFuzzySubstring(qCompact, entry.titleCompact, maxDist);
      if (titleFuzzy) {
        score = Math.max(score, 320 - titleFuzzy.dist * 55);
        if (titleFuzzy.slice) termsOut.add(titleFuzzy.slice);
      }
      const groupFuzzy = findFuzzySubstring(qCompact, entry.groupCompact, maxDist);
      if (groupFuzzy) {
        score = Math.max(score, 260 - groupFuzzy.dist * 45);
        if (groupFuzzy.slice) termsOut.add(groupFuzzy.slice);
      }
      if (isAsciiQuery) {
        for (let i = 0; i < entry.keyWords.length; i += 1) {
          const w = entry.keyWords[i];
          if (w.length < 3) continue;
          const d = editDistance(qCompact, w, maxDist);
          if (d <= maxDist) {
            score = Math.max(score, 310 - d * 55);
            termsOut.add(w);
          }
        }
        // 英文拼音 1 字打错容错（严格按音节边界对齐并反标命中中文词，如 shuaidian -> shuaijian「衰减」）
        if (qLen >= 5) {
          const pyFuzzyTitle = findSyllableAlignedFuzzyPinyin(qCompact, entry.titlePy, 1);
          if (pyFuzzyTitle) {
            score = Math.max(score, 275 - pyFuzzyTitle.dist * 50);
            const span = mapFullPinyinSpanToSource(entry.titlePy, pyFuzzyTitle.variant, pyFuzzyTitle.start, pyFuzzyTitle.len);
            if (span) termsOut.add(span);
          }
          const pyFuzzyGroup = findSyllableAlignedFuzzyPinyin(qCompact, entry.groupPy, 1);
          if (pyFuzzyGroup) {
            score = Math.max(score, 235 - pyFuzzyGroup.dist * 45);
            const span = mapFullPinyinSpanToSource(entry.groupPy, pyFuzzyGroup.variant, pyFuzzyGroup.start, pyFuzzyGroup.len);
            if (span) termsOut.add(span);
          }
        }
      }
      for (let i = 0; i < entry.aliases.length; i += 1) {
        const aFuzzy = findFuzzySubstring(qCompact, entry.aliases[i].compact, maxDist);
        if (aFuzzy) {
          score = Math.max(score, 270 - aFuzzy.dist * 50);
          if (aFuzzy.slice) termsOut.add(aFuzzy.slice);
        }
      }
    }

    // 2) 中文紧凑有序子序列（例如「向量精」命中「向量存储精度」）
    if (isCjkQuery && qLen >= 2) {
      const titleSub = tightSubsequence(qCompact, entry.titleCompact, { maxExtra: 2, maxGap: 2, minRatio: 0.6 });
      if (titleSub) {
        score = Math.max(score, Math.round(230 + titleSub.ratio * 95));
        for (let i = 0; i < titleSub.chars.length; i += 1) termsOut.add(titleSub.chars[i]);
      }
      const groupSub = tightSubsequence(qCompact, entry.groupCompact, { maxExtra: 2, maxGap: 2, minRatio: 0.6 });
      if (groupSub) {
        score = Math.max(score, Math.round(180 + groupSub.ratio * 75));
        for (let i = 0; i < groupSub.chars.length; i += 1) termsOut.add(groupSub.chars[i]);
      }
    }

    return score;
  }

  function search(index, rawQuery, options) {
    if (!index || !Array.isArray(index.entries)) return [];
    const opts = options || {};
    const limit = Number.isFinite(opts.limit) ? Math.max(1, opts.limit) : 40;
    const minScore = Number.isFinite(opts.minScore) ? opts.minScore : 1;

    const qNorm = normalize(rawQuery);
    const qCompact = compactText(qNorm);
    if (!qNorm || !qCompact) return [];
    const qTokens = qNorm.split(/\s+/).filter((t) => compactText(t).length > 0);
    const synIndex = index.synIndex;
    const results = [];

    // 预计算整句与各词元的同义词展开，避免对 300 条重复查表
    const wholeExpansions = expandQuerySynonyms(synIndex, qNorm, { isMultiToken: qTokens.length > 1 });
    const tokenExpansions = qTokens.length > 1 ? qTokens.map((t) => expandQuerySynonyms(synIndex, t)) : null;

    const entries = index.entries;
    for (let i = 0; i < entries.length; i += 1) {
      const entry = entries[i];
      const termsOut = new Set();

      // 整句评估
      const direct = scoreDirectLayer(entry, qNorm, qCompact, termsOut);
      const bigramScore = direct.score < 660 ? scoreBigramLayer(entry, qCompact, termsOut) : 0;
      const synHit = scoreSynonymLayer(entry, wholeExpansions, termsOut);
      const pyScore = scorePinyinLayer(entry, qCompact, termsOut);
      const fuzzyScore = direct.score === 0 && pyScore === 0 ? scoreFuzzyLayer(entry, qCompact, termsOut) : 0;

      let score = direct.score;
      let matchKind = direct.score > 0 ? "exact" : "";
      let reason = "";
      let matchedAlias = "";

      if (synHit && synHit.score > score) {
        score = synHit.score;
        matchKind = "alias";
        matchedAlias = synHit.cue;
        reason = "别名：" + synHit.cue;
      } else if (synHit && score > 0) {
        score += Math.round(synHit.score * 0.16);
      }

      if (pyScore > score) {
        score = pyScore;
        matchKind = "pinyin";
        reason = "拼音匹配";
        matchedAlias = "";
      }

      if (bigramScore > score) {
        score = bigramScore;
        matchKind = "bigram";
        reason = "语义切词";
        matchedAlias = "";
      }

      if (fuzzyScore > score) {
        score = fuzzyScore;
        matchKind = "fuzzy";
        reason = "容错匹配";
        matchedAlias = "";
      }

      // 多词联合评分（例如「检索 精度」「群聊 衔接」「float16 向量」）
      if (qTokens.length > 1) {
        let hitCount = 0;
        let tokenSum = 0;
        let tokenKind = "";
        let tokenReason = "";
        let tokenAlias = "";
        for (let t = 0; t < qTokens.length; t += 1) {
          const tok = qTokens[t];
          const tokCompact = compactText(tok);
          if (!tokCompact) continue;
          const tDirect = scoreDirectLayer(entry, tok, tokCompact, termsOut);
          const tSyn = scoreSynonymLayer(entry, tokenExpansions[t], termsOut);
          const tPy = scorePinyinLayer(entry, tokCompact, termsOut);
          const tBigram = tDirect.score < 500 ? scoreBigramLayer(entry, tokCompact, termsOut) : 0;
          const tFuzzy = tDirect.score === 0 && tPy === 0 ? scoreFuzzyLayer(entry, tokCompact, termsOut) : 0;

          let ts = tDirect.score;
          let tk = tDirect.score > 0 ? "exact" : "";
          let tr = "";
          let ta = "";
          if (tSyn && tSyn.score > ts) {
            ts = tSyn.score;
            tk = "alias";
            ta = tSyn.cue;
            tr = "别名：" + tSyn.cue;
          }
          if (tPy > ts) {
            ts = tPy;
            tk = "pinyin";
            tr = "拼音匹配";
            ta = "";
          }
          if (tBigram > ts) {
            ts = tBigram;
            tk = "bigram";
            tr = "语义切词";
            ta = "";
          }
          if (tFuzzy > ts) {
            ts = tFuzzy;
            tk = "fuzzy";
            tr = "容错匹配";
            ta = "";
          }

          if (ts > 0) {
            hitCount += 1;
            tokenSum += ts;
            if (!tokenKind || tk === "alias" || tk === "pinyin") {
              tokenKind = tk;
              tokenReason = tr;
              tokenAlias = ta;
            }
          }
        }

        if (hitCount > 0) {
          const avg = Math.round(tokenSum / qTokens.length);
          const allHit = hitCount === qTokens.length;
          // 双词查询要求全命中（避免「向量 随便乱打」靠单侧词高分误命）；3 词及以上仅允许最多缺失 1 词且严格降权
          const partialOk = !allHit && qTokens.length >= 3 && hitCount >= qTokens.length - 1 && hitCount / qTokens.length >= 0.67;
          const multiScore = allHit ? avg + 340 : partialOk ? Math.round(avg * 0.45) : 0;
          if (multiScore > score) {
            score = multiScore;
            matchKind = tokenKind || "exact";
            reason = tokenReason;
            matchedAlias = tokenAlias;
          } else if (!allHit && !partialOk && direct.score === 0 && pyScore === 0) {
            score = 0;
          }
        } else if (direct.score === 0 && pyScore === 0) {
          score = 0;
        }
      }

      if (score >= minScore) {
        results.push({
          item: entry.item,
          score: score + entry.priority,
          rawScore: score,
          matchKind: matchKind || "exact",
          reason,
          matchedAlias,
          matchedTerms: Array.from(termsOut).filter(Boolean),
          _order: entry.index,
        });
      }
    }

    results.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score;
      if (b.rawScore !== a.rawScore) return b.rawScore - a.rawScore;
      return a._order - b._order;
    });

    return results.slice(0, limit).map((r) => ({
      item: r.item,
      score: r.score,
      matchKind: r.matchKind,
      reason: r.reason,
      matchedAlias: r.matchedAlias,
      matchedTerms: r.matchedTerms,
    }));
  }

  function highlight(text, matchedTerms, options) {
    const raw = String(text ?? "");
    if (!raw) return "";
    const terms = Array.isArray(matchedTerms) ? matchedTerms : [];
    if (!terms.length) return escapeHtml(raw);

    const markClass = (options && options.markClass) || "cfg-search-mark";
    const lower = raw.toLowerCase();
    const cleaned = [];
    const seen = new Set();

    for (let i = 0; i < terms.length; i += 1) {
      const t = String(terms[i] ?? "").trim().toLowerCase();
      if (!t || seen.has(t)) continue;
      seen.add(t);
      cleaned.push(t);
    }
    if (!cleaned.length) return escapeHtml(raw);

    // 较长匹配词优先，避免单字拆碎整词高亮
    cleaned.sort((a, b) => b.length - a.length);

    const ranges = [];
    for (let i = 0; i < cleaned.length; i += 1) {
      const term = cleaned[i];
      // 若已有 >=2 字词命中文本，则跳过单字噪音高亮
      if (term.length === 1 && ranges.length > 0) continue;
      let pos = 0;
      while (pos < lower.length) {
        const found = lower.indexOf(term, pos);
        if (found < 0) break;
        ranges.push([found, found + term.length]);
        pos = found + term.length;
      }
    }

    if (!ranges.length) return escapeHtml(raw);
    ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1]);

    const merged = [ranges[0].slice()];
    for (let i = 1; i < ranges.length; i += 1) {
      const prev = merged[merged.length - 1];
      const cur = ranges[i];
      if (cur[0] <= prev[1]) {
        if (cur[1] > prev[1]) prev[1] = cur[1];
      } else {
        merged.push(cur.slice());
      }
    }

    let out = "";
    let cursor = 0;
    const openTag = '<mark class="' + escapeHtml(markClass) + '">';
    for (let i = 0; i < merged.length; i += 1) {
      const start = merged[i][0];
      const end = merged[i][1];
      if (start > cursor) out += escapeHtml(raw.slice(cursor, start));
      out += openTag + escapeHtml(raw.slice(start, end)) + "</mark>";
      cursor = end;
    }
    if (cursor < raw.length) out += escapeHtml(raw.slice(cursor));
    return out;
  }

  // ============================================================
  // 面板统一导航与功能搜索注册表（legacy.html 与 people.html 唯一单一真相源）
  // 后续扩展视图（如记忆星图等）只需调用 MemorySearchEngine.registerPanelSearchEntries(...)
  // 即可同时在控制台与「她记得的人」首页的 Ctrl+K 中立即可搜。
  // ============================================================
  const PANEL_MODULE_LABELS = Object.freeze({
    appearance: "外观",
    atlas: "记忆星图",
    memory_capture: "记忆捕获",
    scope_control: "范围控制",
    portrait: "统一画像",
    memory_assertions: "记忆断言",
    memory_summary: "记忆摘要",
    historical_chat_import: "历史聊天导入",
    retrieval: "检索",
    retrieval_advanced: "检索进阶",
    source_semantic: "原文语义",
    memory_injection: "记忆注入",
    memory_humanization: "拟人化记忆",
    conversation_memory: "对话记忆",
    conversation_memory_advanced: "对话记忆进阶",
    core_memory: "核心记忆",
    context_orchestration: "上下文编排",
    context_orchestration_advanced: "上下文编排进阶",
    persona_memory: "记得这个人",
    private_companion_bridge: "陪伴桥接",
    visibility: "可见性",
    memory_tools: "记忆工具",
    memory_reconstruction: "记忆重建",
    knowledge_graph: "知识图谱",
    livingmemory_migration: "旧版记忆迁移",
    maintenance: "维护",
    maintenance_audit: "记忆审计",
    maintenance_decay: "记忆衰减",
    startup: "启动",
    performance: "性能调优",
    identity: "跨平台身份",
    external_api: "外部记忆接口",
    recall_gate: "语义召回门控",
  });

  const PANEL_PERF_PARAM_ALIASES = Object.freeze({
    "performance.sqlite_cache_size_mb": ["页缓存", "cache_size", "sqlite缓存", "省内存", "低配机", "数据库缓存"],
    "performance.sqlite_mmap_size_mb": ["内存映射", "mmap", "mmap_size", "机械硬盘", "NAS", "卡顿"],
    "performance.sqlite_read_pool_size": ["连接池", "读连接池", "并发读", "read_pool", "多群卡顿"],
    "performance.sqlite_synchronous": ["落盘", "同步策略", "synchronous", "机械硬盘", "防断电", "写盘"],
    "retrieval_advanced.vector_precision": ["向量精度", "半精度", "float16", "float32", "省内存", "瘦身"],
    "retrieval_advanced.vector_snapshot_cache_mb": ["向量缓存", "快照缓存", "vector_snapshot_cache_mb", "省内存", "大内存"],
    "retrieval_advanced.startup_vector_warmup_enabled": ["启动预热", "向量预热", "冷启动", "开机卡顿"],
    "retrieval_advanced.embedding_background_concurrency": ["向量并发", "补索引并发", "限流"],
    "memory_injection.hook_request_budget_seconds": ["钩子预算", "超时预算", "等待上限", "卡顿", "漏记忆"],
    "retrieval_advanced.recall_latency_budget_ms": ["召回预算", "精排预算", "延迟", "卡顿"],
    "maintenance.wal_checkpoint_min_bytes": ["WAL", "wal截断", "日志阈值", "释放空间"],
    "startup.background_grace_seconds": ["启动宽限期", "错峰启动", "开机卡顿"],
    "atlas.perf_tier": ["记忆星图性能档位", "星图性能", "星图档位", "星图性能档位", "atlas.perf_tier", "perf_tier"],
    "atlas.max_vector_points": ["星海点数上限", "星海最大点数上限", "星海点数", "max_vector_points", "max_stars"],
    "atlas.max_clusters": ["星团数量上限", "星团最大聚类数", "星团聚类数", "max_clusters"],
    "atlas.core_graph_max_nodes": ["核心关系网节点上限", "关系网节点上限", "核心图谱上限", "core_graph_max_nodes"],
    "atlas.full_graph_max_nodes": ["完整关系网节点上限", "关系网节点上限", "完整图谱上限", "full_graph_max_nodes"],
    "atlas.cache_ttl_seconds": ["星图缓存有效期", "星图缓存", "缓存刷新周期", "cache_ttl_seconds"],
    "atlas.background_prewarm_enabled": ["星图后台预热", "星图后台自动预热", "background_prewarm_enabled", "prewarm"],
    "retrieval_advanced.sq8_quantization_mode": ["SQ8", "标量量化", "sq8_rerank", "sq8_quantization_mode", "2 阶段 SQ8 量化加速"],
    "retrieval_advanced.sq8_coarse_top_k": ["SQ8粗筛", "粗筛宽度", "sq8_coarse_top_k", "SQ8 粗筛候选宽度"],
    "performance.sqlite_journal_mode": ["日志模式", "数据库日志模式", "WAL", "DELETE", "sqlite_journal_mode", "Docker", "NAS"],
  });

  // 字段级规范别名表（legacy.html 与 people.html 共享，确保 UI 卡片文案、俗称与底层配置键双向命中）
  const PANEL_FIELD_ALIASES = Object.freeze({
    "persona_memory.group_regulars_enabled": ["群聊熟人锚点", "群熟人", "常见熟人", "群聊熟人", "group_regulars"],
    "persona_memory.group_regulars_limit": ["群聊熟人展示人数", "群熟人人数", "熟人上限", "group_regulars_limit"],
    "persona_memory.group_regulars_max_chars": ["群聊熟人锚点字数上限", "群熟人字数", "group_regulars_max_chars"],
    "memory_tools.enable_people_tool": ["群成员与熟人查询工具", "群成员查询", "群熟人工具", "memory_companion_people"],
    "retrieval.mode": ["自动（有重排模型时自动启用）", "基础检索（语义 + 关键词）", "强制重排"],
    "retrieval.multi_turn_window_enabled": [
      "retrieval_advanced.multi_turn_window_enabled",
      "multi_turn_window_enabled",
      "结合最近几条消息自然联想",
      "多消息窗口无感联想",
      "多消息窗口",
      "多轮无感联想",
      "上下文窗口联想",
      "前几条消息联想",
      "最近消息联想",
      "位置无关联想",
      "multi_turn_window",
      "recent_turns",
    ],
    "retrieval.csls_hubness_enabled": [
      "retrieval_advanced.csls_hubness_enabled",
      "csls_hubness_enabled",
      "防止泛泛的老记忆霸占前排",
      "CSLS 去老记忆霸榜校正",
      "去老记忆霸榜",
      "老记忆霸榜",
      "去Hubness",
      "CSLS去偏",
      "中心化去偏",
      "万能记忆霸榜",
      "hubness",
      "csls",
    ],
    "retrieval.fuzzy_correction_enabled": [
      "memory_tools.fuzzy_correction_enabled",
      "fuzzy_correction_enabled",
      "聊天中自然修改或忘掉旧记忆",
      "自然语言模糊纠错与画像联动",
      "模糊纠错",
      "自然语言纠错",
      "改记忆",
      "记忆纠错",
      "纠错级联",
      "memory_companion_correct",
      "supersede_value",
      "rectify_error",
      "retract_forget",
    ],
    "memory_capture.proposal_mode": ["混合模式（推荐）", "阶段总结优先", "仅显式记住"],
    "memory_capture.write_gate_async_timeout_seconds": [
      "capture.write_gate_async_timeout_seconds",
      "write_gate_async_timeout_seconds",
      "后台摘要质量检查等待上限",
      "摘要校验超时",
      "防出戏超时",
      "记忆异步摘要写门控超时",
      "后台摘要门控超时",
      "摘要门控超时",
      "写入门控超时",
      "异步摘要写门控超时",
      "summary_narrative_frame",
      "防出戏校验",
    ],
    "context_orchestration.query_mode": ["按当前消息检索", "带保护的陪伴协同", "陪伴上下文增强"],
    "livingmemory_migration.default_review_status": ["直接生效（auto）", "进入待复核（pending）"],
    "historical_chat_import.max_upload_mb": [
      "历史聊天导入单文件大小上限",
      "单文件上传上限",
      "大文件导入",
      "分片上传",
      "Telegram result.json",
      "413",
    ],
    "retrieval_advanced.vector_precision": [
      "标准精度（float32 · 推荐）",
      "半精度省流（float16 · 空间直降 75%）",
      "标准精度",
      "半精度省流",
      "空间直降 75%",
    ],
    "performance.profile": [
      "智能自动（按机器与容器内存自动推荐）",
      "省资源（1–2G 低配云服 / Docker 容器）",
      "均衡推荐（4–8G 日常主机）",
      "高性能（16G+ 桌面机 / 大记忆库）",
      "慢盘 / 稳妥兼容（机械硬盘 / NAS / 弱网）",
      "性能档位",
      "5档总开关",
      "0跟随档位",
      "自动预算",
    ],
    "portrait.portrait_allow_owner_sensitivity_override": [
      "私聊画像敏感度",
      "私聊画像敏感度放宽",
      "放宽画像",
      "放宽画像敏感度",
      "过敏",
      "过敏不能记",
      "医疗",
      "地址",
      "行程",
      "敏感信息画像",
      "owner_sensitivity_override",
    ],
    "performance.sqlite_synchronous": ["跟随性能档位（auto）", "常规平衡（NORMAL）", "严格防断电（FULL）"],
    "maintenance.backup_max_total_mb": [
      "滚动备份空间配额",
      "备份空间配额",
      "空间配额",
      "备份配额",
      "配额",
      "备份总容量上限",
      "备份容量上限",
      "备份上限",
      "滚动备份",
    ],
    "maintenance.backup_retention_days": [
      "滚动备份保留天数",
      "备份保留天数",
      "保留天数",
      "滚动备份",
    ],
    "maintenance.daily_backup_enabled": [
      "每日自动滚动备份",
      "每日自动备份",
      "自动备份",
      "滚动备份开关",
      "滚动备份",
    ],
    "maintenance.backup_dir": [
      "自动备份保存目录",
      "备份路径",
      "备份目录",
      "自定义备份路径",
      "备份位置",
      "滚动备份目录",
      "backup_dir",
    ],
    "external_api.enabled": ["外部记忆接口", "外部记忆 API", "MCP 桥接", "外部开关", "外部接口"],
    "external_api.listen_host": ["独立回环监听地址", "监听地址", "回环地址", "外部监听"],
    "external_api.listen_port": ["独立回环监听端口", "监听端口", "外部端口", "MCP 端口"],
    "external_api.allow_remote": ["允许非本机地址访问", "远程访问", "非本机访问", "局域网访问"],
    "external_api.default_rate_limit_rpm": ["默认每分钟请求上限", "读取限流", "请求限流", "RPM", "限流"],
    "external_api.default_write_limit_rpm": ["默认每分钟写入上限", "写入限流", "写限流", "写入速率上限", "write_limit_rpm"],
    "external_api.audit_retention_days": ["外部接口审计日志保留天数", "审计日志保留天数", "外部审计"],
    "atlas.perf_tier": ["星图性能", "星图性能档位", "记忆星图性能档位", "星图画质", "星图渲染档位", "渲染档位", "极速档", "均衡档", "高画质"],
    "atlas.max_vector_points": ["星海最大点数上限", "星海点数", "星图点数上限", "星图高级"],
    "atlas.max_clusters": ["星团最大聚类数", "星图聚类数", "星团数量"],
    "atlas.core_graph_max_nodes": ["核心关系网节点上限", "核心图谱节点", "星图核心节点"],
    "atlas.full_graph_max_nodes": ["完整关系网节点上限", "完整图谱节点", "星图完整节点"],
    "atlas.cache_ttl_seconds": ["星图缓存有效期", "星图缓存", "星图刷新间隔"],
    "atlas.background_prewarm_enabled": ["星图后台自动预热", "星图预热", "后台预热"],
    "recall_gate.mode": [
      "语义召回门控模式",
      "召回门控",
      "语义门控",
      "自动复用决策总线并安全降级（auto · 推荐）",
      "仅使用语义决策（laya_only）",
      "仅使用本地规则（rules_only）",
      "关闭语义召回门控（off）",
    ],
    "recall_gate.timeout_seconds": [
      "语义召回门控超时",
      "语义召回门控超时（秒）",
      "门控超时",
      "召回门控超时",
    ],
    "memory_summary.thinking_mode": [
      "总结思考强度",
      "思考模式",
      "低思考",
      "低档思考",
      "省流思考",
      "关闭思考",
      "推理思考",
      "思考强度",
      "reasoning",
      "reasoning_effort",
      "thinking_mode",
      "低档思考（推荐，兼顾质量与省流）",
      "关闭思考（最低延迟）",
      "沿用模型默认配置",
    ],
    "memory_summary.group_coalesce_quiet_seconds": [
      "活跃群静默合批等待",
      "活跃群静默合批",
      "群聊合批",
      "批量总结",
      "合批等待",
      "静默合批",
      "动态合批",
      "活跃群合批",
      "防碎裂总结",
      "group_coalesce",
      "group_coalesce_quiet_seconds",
    ],
    "memory_summary.group_coalesce_max_wait_seconds": [
      "活跃群合批最长等待",
      "合批最长等待",
      "群聊合批",
      "批量总结",
      "合批等待",
      "静默合批",
      "动态合批",
      "活跃群合批",
      "防碎裂总结",
      "group_coalesce",
      "group_coalesce_max_wait_seconds",
    ],
    "memory_summary.failure_circuit_threshold": [
      "总结接口熔断阈值",
      "总结熔断",
      "全局熔断",
      "402熔断",
      "惊群保护",
      "failure_circuit_threshold",
    ],
    "memory_summary.max_transient_retries": [
      "单批瞬时故障重试上限",
      "瞬时重试上限",
      "防无限重试",
      "max_transient_retries",
    ],
    "memory_summary.quarantine_max_auto_requeues": [
      "隔离批次最大自动重排轮次",
      "自动重排上限",
      "毒丸批次",
      "quarantine_max_auto_requeues",
    ],
    "memory_summary.daily_max_calls": [
      "全局每日总结调用上限",
      "每日调用上限",
      "每日次数上限",
      "防烧额度",
      "daily_max_calls",
    ],
    "memory_summary.daily_max_tokens": [
      "全局每日总结 Token 上限",
      "每日Token上限",
      "每日预算刹车",
      "防烧Token",
      "daily_max_tokens",
    ],
    "memory_summary.private_coalesce_quiet_seconds": [
      "私聊连发静默合批等待",
      "私聊静默合批",
      "私聊合批",
      "连发气泡合批",
      "防碎裂总结",
      "private_coalesce",
      "private_coalesce_quiet_seconds",
    ],
    "memory_summary.topic_segmentation_enabled": [
      "启用总结主题分段",
      "总结主题分段",
      "主题分段",
      "话题分段",
      "穿插话题拆分",
      "防检索串味",
      "topic_segments",
      "topic_segmentation_enabled",
    ],
  });

  const PANEL_NAV_ENTRIES = [
    // ---------- 17 个控制台主视图 ----------
    {
      key: "overview",
      kind: "view",
      viewId: "overview",
      title: "总览",
      navLabel: "总览",
      group: "面板视图 · 总览",
      desc: "记忆库规模、范围分布与联动状态的整体快照",
      aliases: ["总览", "概览", "首页", "状态总览", "记忆终端", "记忆库总览", "Overview", "overview"],
      priority: -4,
    },
    {
      key: "navigate",
      kind: "view",
      viewId: "navigate",
      title: "记忆导航",
      navLabel: "记忆导航",
      group: "面板视图 · 记忆库",
      desc: "按记忆归属进入：私聊、群聊、用户档案、Bot 个人、核心记忆与外部接口",
      aliases: ["记忆导航", "记忆库", "按范围浏览", "私聊记忆", "群聊记忆", "用户档案", "Library", "Navigate", "navigate"],
      priority: -4,
    },
    {
      key: "inspect",
      kind: "view",
      viewId: "inspect",
      title: "记忆检视",
      navLabel: "记忆检视",
      group: "面板视图 · 记忆库",
      desc: "按范围、类型、可见性和生命周期筛选，逐条核对 46 项记忆参数、用原文重新总结与批量操作",
      aliases: [
        "记忆检视",
        "记忆库",
        "记忆列表",
        "记忆明细",
        "编辑记忆",
        "检索记忆",
        "用原文重新总结",
        "原文重新总结",
        "重新总结",
        "批量操作",
        "记忆批量操作",
        "Library",
        "Inspect",
        "inspect",
      ],
      priority: -4,
    },
    {
      key: "core",
      kind: "view",
      viewId: "core",
      title: "核心记忆",
      navLabel: "核心记忆",
      group: "面板视图 · 记忆库",
      desc: "始终参与注入的稳定事实、规则与边界，按作用域与优先级排序",
      aliases: ["核心记忆", "记忆库", "常驻记忆", "核心规则", "稳定事实", "边界偏好", "Core", "core", "core_memory"],
      priority: -4,
    },
    {
      key: "botlife",
      kind: "view",
      viewId: "botlife",
      title: "Bot 日程与相册",
      navLabel: "Bot 日程与相册",
      group: "面板视图 · 记忆库",
      desc: "Bot 自己的一天：日程安排、每日状态、相册、主观记忆与细化片段",
      aliases: ["Bot日程与相册", "日程与相册", "日程相册", "Bot日程", "个人相册", "每日状态", "主观记忆", "记忆库", "Bot Self", "botlife"],
      priority: -4,
    },
    {
      key: "atlas.overview",
      kind: "view",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "",
      href: "./legacy.html#atlas",
      title: "记忆星图",
      navLabel: "记忆星图",
      group: "快捷入口 · 洞察",
      desc: "在真实向量语义星海与人物话题脉络中漫游记忆，支持立体 3D、语义探针、时光轴回放与记忆明信片。",
      aliases: [
        "记忆星图",
        "星图",
        "知识图谱",
        "向量空间",
        "atlas",
        "memory atlas",
        "jyxt",
        "xt",
        "zstp",
        "xlkj",
      ],
      priority: 68,
    },
    {
      key: "atlas.vector_space",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "dim:3d",
      href: "./legacy.html?view=atlas&tab=vector&dim=3d#atlas",
      title: "记忆星图 · 语义星海与立体 3D",
      group: "记忆星图 · 洞察",
      desc: "在真实嵌入向量空间中探索记忆星团与聚类轮廓，支持 2D 与 WebGL2 立体 3D 无缝切换。",
      aliases: [
        "语义星海",
        "立体 3D",
        "立体3D",
        "3D 星图",
        "3D",
        "向量空间",
        "星海",
        "星团",
        "WebGL2",
        "yyxh",
        "lt3d",
        "vector",
        "3d",
        "atlas",
      ],
      priority: 18,
    },
    {
      key: "atlas.graph",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "tab:graph",
      href: "./legacy.html?view=atlas&tab=graph#atlas",
      title: "记忆星图 · 脉络图谱",
      group: "记忆星图 · 洞察",
      desc: "按人物、话题、群聊与 Bot 展开三层渐进式知识关系图谱与 1–2 跳星轨子图。",
      aliases: [
        "脉络图谱",
        "知识图谱",
        "关系图谱",
        "人物脉络",
        "星轨",
        "mltp",
        "zstp",
        "graph",
        "ego",
        "atlas",
      ],
      priority: 18,
    },
    {
      key: "atlas.probe",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "focus:probe",
      href: "./legacy.html?view=atlas&focus=probe#atlas",
      title: "记忆星图 · 语义探针",
      group: "记忆星图 · 洞察",
      desc: "输入自然语言实时发射语义射线，在向量星海中点亮最相近的 Top-K 记忆并查看相似度。",
      aliases: [
        "语义探针",
        "探针",
        "语义射线",
        "向量探针",
        "相似检索",
        "yytz",
        "probe",
        "atlas",
      ],
      priority: 18,
    },
    {
      key: "atlas.timeline",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "focus:timeline",
      href: "./legacy.html?view=atlas&focus=timeline#atlas",
      title: "记忆星图 · 时光轴回放",
      group: "记忆星图 · 洞察",
      desc: "沿月份直方图拖动或播放记忆成长轨迹，回看记忆星空逐渐点亮的过程。",
      aliases: [
        "时光轴",
        "时光胶片",
        "时间轴",
        "时光回放",
        "记忆轨迹",
        "sgz",
        "timeline",
        "atlas",
      ],
      priority: 18,
    },
    {
      key: "atlas.postcard",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "focus:postcard",
      href: "./legacy.html?view=atlas&focus=postcard#atlas",
      title: "记忆星图 · 记忆明信片与导出",
      group: "记忆星图 · 洞察",
      desc: "将当前星图视角定制为 2× 高清记忆明信片 PNG，或导出子图 JSON。",
      aliases: [
        "记忆明信片",
        "明信片",
        "星图快照",
        "导出星图",
        "导出明信片",
        "jymxp",
        "mxp",
        "postcard",
        "snapshot",
        "atlas",
      ],
      priority: 18,
    },
    {
      key: "atlas.defaults",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "focus:defaults",
      href: "./legacy.html?view=atlas&action=defaults#atlas",
      title: "记忆星图 · 14 项启动默认显示设置",
      group: "记忆星图 · 默认设置",
      desc: "打开星图启动默认显示设置面板，统一配置默认 2D/3D、配色、星云底雾、连线亮度与画质档位等 14 项偏好。",
      aliases: [
        "星图默认设置",
        "星图14项默认设置",
        "默认显示设置",
        "星图启动默认",
        "星图显示偏好",
        "重置出厂默认",
        "atlas_defaults",
        "xtmrsz",
        "atlas",
      ],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: {} },
      priority: 22,
    },
    {
      key: "atlas_defaults.dim_mode",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefDimMode",
      atlasDefaultKey: "dim_mode",
      inlineControl: "atlas_dim_mode",
      href: "./legacy.html?view=atlas&action=defaults&setting=dim_mode#atlas",
      title: "星图默认维度（平面 2D / 立体 3D）",
      group: "记忆星图 · 默认设置",
      desc: "配置每次进入记忆星图时的默认维度（2D 平面星图或 WebGL2 立体 3D 星海）。",
      aliases: ["星图默认维度", "默认维度", "星图默认2D", "星图默认3D", "星图默认2D/3D", "dim_mode", "atlas_defaults.dim_mode", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "dim_mode" } },
      priority: 16,
    },
    {
      key: "atlas_defaults.view_mode",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefViewMode",
      atlasDefaultKey: "view_mode",
      href: "./legacy.html?view=atlas&action=defaults&setting=view_mode#atlas",
      title: "星图默认视图（语义分布 / 关系图谱）",
      group: "记忆星图 · 默认设置",
      desc: "配置每次打开记忆星图时优先进入向量语义星海还是人物脉络关系图谱。",
      aliases: ["星图默认视图", "默认视图", "星图启动视图", "默认语义星海", "默认关系网", "view_mode", "atlas_defaults.view_mode", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "view_mode" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.projection_mode",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefProjectionMode",
      atlasDefaultKey: "projection_mode",
      href: "./legacy.html?view=atlas&action=defaults&setting=projection_mode#atlas",
      title: "星图默认语义投影方式（语义聚类 / 正交坐标）",
      group: "记忆星图 · 默认设置",
      desc: "配置语义星海启动默认采用流形聚类布局（manifold）还是正交主成分坐标（pca）。",
      aliases: ["语义投影方式", "默认投影", "流形投影", "PCA坐标", "正交语义坐标", "projection_mode", "atlas_defaults.projection_mode", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "projection_mode" } },
      priority: 14,
    },
    {
      key: "atlas_defaults.graph_tier",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefGraphTier",
      atlasDefaultKey: "graph_tier",
      href: "./legacy.html?view=atlas&action=defaults&setting=graph_tier#atlas",
      title: "星图默认图谱展开层级（宏观关系 / 完整图谱）",
      group: "记忆星图 · 默认设置",
      desc: "配置关系图谱默认显示核心宏观关系网还是完整知识图谱层级。",
      aliases: ["图谱展开层级", "关系网层级", "宏观关系", "完整图谱", "默认图谱层级", "graph_tier", "atlas_defaults.graph_tier", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "graph_tier" } },
      priority: 14,
    },
    {
      key: "atlas_defaults.star_colorway",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefStarColorway",
      atlasDefaultKey: "star_colorway",
      href: "./legacy.html?view=atlas&action=defaults&setting=star_colorway#atlas",
      title: "星图默认配色与画面风格",
      group: "记忆星图 · 默认设置",
      desc: "配置星图启动默认画面风格：天文星表、宣纸图版、语义星彩或鎏金星河。",
      aliases: ["星图默认配色", "星图配色", "星图画面风格", "天文星表", "宣纸图版", "语义星彩", "鎏金星河", "star_colorway", "atlas_defaults.star_colorway", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "star_colorway" } },
      priority: 16,
    },
    {
      key: "atlas_defaults.stage_theme",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefStageTheme",
      atlasDefaultKey: "stage_theme",
      href: "./legacy.html?view=atlas&action=defaults&setting=stage_theme#atlas",
      title: "星图默认画布明暗（深空 / 浅色）",
      group: "记忆星图 · 默认设置",
      desc: "配置星图舞台默认使用深色深空画布或浅色画布背景。",
      aliases: ["背景深空", "星图背景深空", "画布明暗", "星图深色画布", "星图浅色画布", "stage_theme", "atlas_defaults.stage_theme", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "stage_theme" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.color_by",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefColorBy",
      atlasDefaultKey: "color_by",
      href: "./legacy.html?view=atlas&action=defaults&setting=color_by#atlas",
      title: "星图默认着色维度（主题 / 范围 / 类型 / 时间 / 情绪）",
      group: "记忆星图 · 默认设置",
      desc: "配置星点默认按主题星团、私聊/群聊、记忆类型、时间远近或情绪印记着色。",
      aliases: ["默认着色维度", "星图着色", "按主题分组", "按情绪印记", "color_by", "atlas_defaults.color_by", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "color_by" } },
      priority: 14,
    },
    {
      key: "atlas_defaults.show_nebula",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefShowNebula",
      atlasDefaultKey: "show_nebula",
      href: "./legacy.html?view=atlas&action=defaults&setting=show_nebula#atlas",
      title: "星图默认显示星团底雾（星云底雾）",
      group: "记忆星图 · 默认设置",
      desc: "控制进入星图时是否默认渲染柔和的星团底雾与星云光晕背景。",
      aliases: ["星云底雾", "星团底雾", "星云光晕", "底雾开关", "show_nebula", "atlas_defaults.show_nebula", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "show_nebula" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.show_hulls",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefShowHulls",
      atlasDefaultKey: "show_hulls",
      href: "./legacy.html?view=atlas&action=defaults&setting=show_hulls#atlas",
      title: "星图默认显示社群疆域（星团轮廓）",
      group: "记忆星图 · 默认设置",
      desc: "控制进入星图时是否默认显示各主题星团的社群疆域边界轮廓。",
      aliases: ["社群疆域", "星团轮廓", "聚类轮廓", "边界轮廓", "show_hulls", "atlas_defaults.show_hulls", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "show_hulls" } },
      priority: 14,
    },
    {
      key: "atlas_defaults.motion_enabled",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefMotionEnabled",
      atlasDefaultKey: "motion_enabled",
      href: "./legacy.html?view=atlas&action=defaults&setting=motion_enabled#atlas",
      title: "星图默认启用缓慢漂移（自动旋转 / 星系流光）",
      group: "记忆星图 · 默认设置",
      desc: "控制星图打开后是否默认开启柔和星海漂移与缓慢旋转动效。",
      aliases: ["自动旋转", "缓慢漂移", "星系流光", "星图漂移", "星图旋转", "motion_enabled", "atlas_defaults.motion_enabled", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "motion_enabled" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.edge_style",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefEdgeStyle",
      atlasDefaultKey: "edge_style",
      href: "./legacy.html?view=atlas&action=defaults&setting=edge_style#atlas",
      title: "星图默认连线风格与密度",
      group: "记忆星图 · 默认设置",
      desc: "配置默认连线密度样式：主题连线、完整骨架或仅聚焦连线。",
      aliases: ["连线密度", "连线风格", "主题连线", "完整骨架", "仅聚焦连线", "edge_style", "atlas_defaults.edge_style", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "edge_style" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.edge_brightness",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefEdgeBrightness",
      atlasDefaultKey: "edge_brightness",
      href: "./legacy.html?view=atlas&action=defaults&setting=edge_brightness#atlas",
      title: "星图默认连线与星光亮度",
      group: "记忆星图 · 默认设置",
      desc: "调节记忆星图连线与星系流光的默认亮度比例（40%–180%）。",
      aliases: ["星光亮度", "连线亮度", "星图亮度", "星点亮度", "edge_brightness", "atlas_defaults.edge_brightness", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "edge_brightness" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.label_density",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefLabelDensity",
      atlasDefaultKey: "label_density",
      href: "./legacy.html?view=atlas&action=defaults&setting=label_density#atlas",
      title: "星图默认聚类标签密度（精简 / 均衡 / 丰富）",
      group: "记忆星图 · 默认设置",
      desc: "调节星海聚类标签与星团名称的默认显示密度，兼顾视野清爽与信息量。",
      aliases: ["聚类标签", "标签密度", "星团标签", "星点标签", "label_density", "atlas_defaults.label_density", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "label_density" } },
      priority: 15,
    },
    {
      key: "atlas_defaults.perf_tier",
      kind: "action",
      view: "atlas",
      viewId: "atlas",
      focusTarget: "atlasDefPerfTier",
      atlasDefaultKey: "perf_tier",
      href: "./legacy.html?view=atlas&action=defaults&setting=perf_tier#atlas",
      title: "星图默认画质与星点渲染档位",
      group: "记忆星图 · 默认设置",
      desc: "配置星图启动默认渲染画质档位：跟随性能调优、高清画质、均衡画质或省电模式。",
      aliases: ["星图默认画质", "星点大小", "星点渲染画质", "画质档位", "省电模式", "高清画质", "atlas_defaults.perf_tier", "atlas"],
      intent: { page: "legacy", view: "atlas", action: "defaults", target: { atlasDefaultKey: "perf_tier" } },
      priority: 14,
    },
    {
      key: "atlas.perf_tuning",
      kind: "action",
      view: "performance",
      viewId: "performance",
      focusTarget: "group:atlas",
      href: "./legacy.html?view=performance&focus=group%3Aatlas#performance",
      title: "记忆星图性能与画质调优（高级设置）",
      group: "性能调优 · 高级设置",
      desc: "独立调整记忆星图性能档位、星海点数上限、星团聚类数、核心/完整关系网节点上限、缓存有效期与后台自动预热。",
      aliases: [
        "记忆星图性能档位",
        "记忆星图性能与画质调优",
        "星图性能",
        "星图档位",
        "星图性能档位",
        "星海点数上限",
        "星海最大点数上限",
        "星团数量上限",
        "星团最大聚类数",
        "核心关系网节点上限",
        "完整关系网节点上限",
        "关系网节点上限",
        "星图缓存有效期",
        "星图后台预热",
        "星图后台自动预热",
        "atlas.perf_tier",
        "atlas.max_vector_points",
        "atlas.max_clusters",
        "atlas.core_graph_max_nodes",
        "atlas.full_graph_max_nodes",
        "atlas.cache_ttl_seconds",
        "atlas.background_prewarm_enabled",
        "max_vector_points",
        "max_clusters",
        "core_graph_max_nodes",
        "full_graph_max_nodes",
        "cache_ttl_seconds",
        "background_prewarm_enabled",
      ],
      priority: 23,
    },
    {
      key: "microscope",
      kind: "view",
      viewId: "microscope",
      title: "记忆显微镜",
      navLabel: "记忆显微镜",
      group: "面板视图 · 洞察",
      desc: "模拟一次真实召回：看哪些记忆被选中、拿到多少分，以及哪些被过滤掉",
      aliases: ["记忆显微镜", "召回显微镜", "显微镜", "召回测试", "模拟召回", "洞察", "Microscope", "microscope"],
      priority: -4,
    },
    {
      key: "synergy",
      kind: "view",
      viewId: "synergy",
      title: "互动协同",
      navLabel: "互动协同",
      group: "面板视图 · 洞察",
      desc: "表达权威归属、记忆触动趋势与情绪连续性 —— 只读，由陪伴插件主导",
      aliases: ["互动协同", "记忆触动", "情绪连续性", "表达权威", "协同趋势", "洞察", "Synergy", "synergy"],
      priority: -4,
    },
    {
      key: "companion",
      kind: "view",
      viewId: "companion",
      title: "陪伴插件联动",
      navLabel: "陪伴插件",
      group: "面板视图 · 联动",
      desc: "主动陪伴插件的桥接状态、能力开关与个人记忆产出",
      aliases: ["陪伴插件联动", "陪伴插件", "联动状态", "桥接状态", "我会永远陪着你", "能力开关", "联动", "Companion", "companion"],
      priority: -4,
    },
    {
      key: "external",
      kind: "view",
      viewId: "external",
      title: "外部接口与 MCP 桥接",
      navLabel: "外部接口",
      group: "面板视图 · 联动",
      desc: "管理本机受限 API Key、Streamable HTTP / Stdio MCP 桥接与外部插件经 bridge 写入的记忆",
      aliases: ["外部接口与 MCP 桥接", "外部接口与桥接", "外部接口记忆", "外部接口", "外部记忆", "MCP 桥接", "其他插件记忆", "桥接写入", "联动", "External", "external"],
      priority: -4,
    },
    {
      key: "chatimport",
      kind: "view",
      viewId: "chatimport",
      title: "历史聊天导入",
      navLabel: "历史聊天",
      group: "面板视图 · 导入",
      desc: "从当前 QQ 连接读取时段记录，或导入已有聊天文件，确认身份后再生成记忆",
      aliases: ["历史聊天导入", "历史聊天", "聊天记录导入", "QQ历史导入", "QQ导入", "文件导入", "导入", "Chat", "chatimport"],
      priority: -4,
    },
    {
      key: "migrate",
      kind: "view",
      viewId: "migrate",
      title: "维护与迁移",
      navLabel: "维护与迁移",
      group: "面板视图 · 导入",
      desc: "记忆时光机、数据库体检瘦身、功能预设、运维诊断、可移植数据、LivingMemory 迁移与可回滚审计",
      aliases: ["维护与迁移", "记忆时光机", "时光机", "放回时间轴", "放回记忆", "数据库体检", "一键瘦身", "功能预设", "运维诊断", "可移植数据", "旧库迁移", "导入", "Maintenance", "migrate"],
      priority: -4,
    },
    {
      key: "queue",
      kind: "view",
      viewId: "queue",
      title: "排队处理",
      navLabel: "排队处理",
      group: "面板视图 · 导入",
      desc: "排队等待整理的批次，只读；具体等待原因见整理进度，总结失败的会进入「待修复」",
      aliases: ["排队处理", "总结队列", "待整理批次", "等待队列", "整理进度", "导入", "Queue", "Pending", "queue"],
      priority: -4,
    },
    {
      key: "quarantine",
      kind: "view",
      viewId: "quarantine",
      title: "待修复批次",
      navLabel: "待修复批次",
      group: "面板视图 · 导入",
      desc: "被隔离的总结批次：原文事件已冻结，需人工复核后重新排队或放弃",
      aliases: ["待修复批次", "待修复", "隔离批次", "小黑屋", "总结失败", "导入", "Quarantine", "quarantine"],
      priority: -4,
    },
    {
      key: "processed",
      kind: "view",
      viewId: "processed",
      title: "已处理批次",
      navLabel: "已处理批次",
      group: "面板视图 · 导入",
      desc: "已经总结完的批次：产出记忆或确认没有新增，只读",
      aliases: ["已处理批次", "已处理", "历史批次", "已完成批次", "总结历史", "导入", "Processed", "processed"],
      priority: -4,
    },
    {
      key: "config",
      kind: "view",
      viewId: "config",
      title: "模块配置",
      navLabel: "模块配置",
      group: "面板视图 · 设置",
      desc: "按模块调整检索、注入、编排与维护策略，保存后立即写入插件配置",
      aliases: ["模块配置", "全部配置", "插件配置", "参数设置", "设置", "Config", "config"],
      priority: -4,
    },
    {
      key: "prompts",
      kind: "view",
      viewId: "prompts",
      title: "提示词模板",
      navLabel: "提示词模板",
      group: "面板视图 · 设置",
      desc: "可视化微调总结与提取提示词，覆盖内容独立保存在插件数据目录，升级插件不丢失",
      aliases: ["提示词模板", "提示词管理", "提示词编辑", "总结提示词", "提取提示词", "设置", "Prompts", "prompts", "tsc", "tscmb"],
      priority: -4,
    },
    {
      key: "performance",
      kind: "view",
      viewId: "performance",
      title: "性能调优",
      navLabel: "性能调优",
      group: "面板视图 · 设置",
      desc: "按机器配置选择 5 档统一性能策略，也可展开微调数据库与检索底层参数",
      aliases: ["性能调优", "性能档位", "5档一键配置", "防爆内存", "设置", "Performance", "performance"],
      priority: -4,
    },
    {
      key: "acl",
      kind: "view",
      viewId: "acl",
      title: "权限拓扑",
      navLabel: "权限拓扑",
      group: "面板视图 · 设置",
      desc: "谁可以读到哪个窗口的记忆 —— 授权矩阵、单个窗口策略与全局范围开关",
      aliases: ["权限拓扑", "授权矩阵", "跨窗口权限", "窗口策略", "范围开关", "设置", "ACL", "acl"],
      priority: -4,
    },

    // ---------- 高价值快捷操作与功能入口 ----------
    {
      key: "performance.tuning",
      kind: "action",
      viewId: "performance",
      focusTarget: "perfTierGrid",
      title: "性能调优（5 档一键配置）",
      group: "快捷入口 · 设置",
      desc: "自动识别本机/Docker 内存，在智能自动、省资源、均衡推荐、高性能、慢盘兼容间一键切换，也可展开微调 19 项底层参数。",
      aliases: [
        "性能调优",
        "性能档位",
        "省资源",
        "均衡推荐",
        "高性能",
        "慢盘兼容",
        "稳妥兼容",
        "智能自动",
        "低配机",
        "机械硬盘",
        "NAS",
        "卡顿",
        "OOM",
        "防爆内存",
        "performance",
        "eco",
        "balanced",
        "turbo",
        "compat",
        "auto",
      ],
      priority: 24,
    },
    {
      key: "performance.tier.auto",
      kind: "action",
      viewId: "performance",
      focusTarget: "tier:auto",
      title: "性能档位 · 智能自动（默认推荐）",
      group: "性能调优",
      desc: "自动探测物理内存与容器 cgroup 内存上限，自动选择最稳妥档位并开启防爆限幅。",
      aliases: ["智能自动", "自动档", "自动识别", "容器内存", "cgroup", "auto"],
      priority: 10,
    },
    {
      key: "performance.tier.eco",
      kind: "action",
      viewId: "performance",
      focusTarget: "tier:eco",
      title: "性能档位 · 省资源（1–2G 低配云服 / 容器）",
      group: "性能调优",
      desc: "向量半精度省 75% 空间、关闭 mmap 与启动预热、缩小页缓存与并发读连接池，防止低配机器 OOM。",
      aliases: ["省资源", "低配机", "低内存", "省内存", "1G", "2G", "容器", "Docker", "eco", "OOM"],
      priority: 10,
    },
    {
      key: "performance.tier.balanced",
      kind: "action",
      viewId: "performance",
      focusTarget: "tier:balanced",
      title: "性能档位 · 均衡推荐（4–8G 日常主机）",
      group: "性能调优",
      desc: "标准精度无损召回，32MB 页缓存 + 256MB mmap + 3–6 路并发读池，速度与内存兼顾。",
      aliases: ["均衡推荐", "均衡", "常规", "4G", "8G", "balanced"],
      priority: 10,
    },
    {
      key: "performance.tier.turbo",
      kind: "action",
      viewId: "performance",
      focusTarget: "tier:turbo",
      title: "性能档位 · 高性能（16G+ 桌面机 / 大记忆库）",
      group: "性能调优",
      desc: "64 MB 页缓存，最高 1 GB 内存映射，最多 4 路并发读连接。",
      aliases: ["高性能", "狂暴", "大内存", "16G", "32G", "大库", "多群", "turbo"],
      priority: 10,
    },
    {
      key: "performance.tier.compat",
      kind: "action",
      viewId: "performance",
      focusTarget: "tier:compat",
      title: "性能档位 · 慢盘 / 稳妥兼容（机械硬盘 / NAS / 弱网）",
      group: "性能调优",
      desc: "关闭 mmap、开启 FULL 严格落盘保护，并将回复前记忆等待上限放宽至 5 秒减少偶发超时。",
      aliases: ["慢盘", "慢盘兼容", "稳妥兼容", "机械硬盘", "HDD", "NAS", "弱网", "防断电", "卡顿", "compat"],
      priority: 10,
    },
    {
      key: "maintenance.db_optimize",
      kind: "action",
      viewId: "migrate",
      focusTarget: "dbHealthCard",
      title: "数据库体检与一键瘦身",
      group: "快捷入口 · 维护与迁移",
      desc: "查看主库 / WAL / 副库体积、可回收空闲页与向量精度分布；支持一键常规无损瘦身与深度整理压缩（全量 VACUUM）。",
      aliases: [
        "数据库体检",
        "一键瘦身",
        "数据库瘦身",
        "瘦身",
        "体检",
        "压缩",
        "深度压缩",
        "深度整理压缩",
        "释放空间",
        "空闲页",
        "VACUUM",
        "vacuum",
        "freelist",
        "db_health",
        "db_optimize",
        "省空间",
        "转码",
      ],
      priority: 24,
    },
    {
      key: "maintenance.mutation_ledger",
      kind: "action",
      viewId: "migrate",
      focusTarget: "mutationLedgerCard",
      title: "记忆时光机 · 可回滚审计",
      group: "快捷入口 · 维护与迁移",
      desc: "查看近 30 天内睡眠衰减归档、去重合并、孤儿认领与一键重总结的变动快照时间轴，支持按类型筛选与一键放回记忆里。",
      aliases: [
        "记忆时光机",
        "时光机",
        "时光机账本",
        "可回滚审计",
        "放回时间轴",
        "放回记忆",
        "放回记忆里",
        "撤回",
        "撤销整理",
        "回滚",
        "一键回滚",
        "衰减归档回滚",
        "变动时间轴",
        "mutation_ledger",
        "mutation-ledger",
        "time machine",
        "jysgj",
        "sgj",
      ],
      priority: 25,
    },
    {
      key: "maintenance.health_clinic",
      kind: "action",
      viewId: "migrate",
      focusTarget: "healthClinicCard",
      title: "记忆健康诊所（开箱自检与一键自愈）",
      group: "快捷入口 · 维护与迁移",
      desc: "7 项只读诊断探针（防出戏旧记忆、平台别名冲突、旧版局部索引、FTS 漂移、向量指纹冲突、幽灵人物行、人物关联与分量刷新），先预览影响、自动冷备后一键幂等修复。",
      aliases: [
        "记忆健康诊所",
        "健康诊所",
        "记忆诊所",
        "自检",
        "自愈",
        "一键自愈",
        "防出戏",
        "防出戏体检",
        "出戏",
        "出戏记忆",
        "出戏清理",
        "戏内",
        "角色扮演污染",
        "记忆污染",
        "元叙事",
        "元叙事偏移",
        "一键归档",
        "安全归档",
        "meta_narrative",
        "meta_narrative_pollution",
        "人物关联",
        "人物-群聊记忆关联",
        "群聊记忆回溯",
        "分量新鲜度",
        "person_links_and_weight_freshness",
        "ooc",
        "fcx",
        "yxs",
        "平台别名冲突",
        "platform_conflict",
        "onebot_qq",
        "局部索引",
        "FTS 漂移",
        "向量指纹",
        "幽灵人物",
        "健康检查",
        "健康自检",
        "health_clinic",
        "health-clinic",
        "jyjkzs",
        "jkzs",
      ],
      priority: 22,
    },
    {
      key: "prompts.templates",
      kind: "action",
      viewId: "prompts",
      focusTarget: "promptsHeroCard",
      title: "提示词模板管理（总结与提取）",
      group: "快捷入口 · 设置",
      desc: "可视化编辑总结、私聊/群聊提取与睡眠归并提示词，独立保存在数据目录升级不覆盖，带 JSON 输出契约标识与一键恢复默认。",
      aliases: [
        "提示词模板管理",
        "提示词模板",
        "提示词管理",
        "提示词编辑",
        "总结提示词",
        "提取提示词",
        "系统提示词",
        "要求 JSON 输出",
        "恢复默认提示词",
        "prompt",
        "prompts",
        "prompt_overrides",
        "tsc",
        "tscmb",
      ],
      priority: 25,
    },
    {
      key: "inspect.batch",
      kind: "action",
      viewId: "inspect",
      focusTarget: "batch",
      title: "记忆批量操作（归档 / 调重要度 / 导出 / 删除）",
      group: "快捷入口 · 记忆库",
      desc: "在记忆检查页勾选多条记忆（支持 Shift 连选与全选），底部浮现批量操作工具栏，一键归档、调重要度、导出 JSON/Markdown 或二次确认删除。",
      aliases: [
        "批量操作",
        "记忆批量操作",
        "多选记忆",
        "批量归档",
        "批量删除",
        "批量导出",
        "导出勾选记忆",
        "批量调整重要度",
        "batch",
        "plcz",
      ],
      priority: 24,
    },
    {
      key: "external_api.console",
      kind: "action",
      viewId: "external",
      focusTarget: "externalApiCard",
      title: "外部记忆 API 与 MCP 桥接控制台",
      group: "快捷入口 · 联动与接口",
      desc: "管理本机受限 API Key（独立读写限流与人设/用户白名单）、热同步监听状态、查看调用审计，并一键复制 5 套 Harness 接入模板（Streamable HTTP / Stdio MCP / Codex / OpenAPI / 协作规则）。",
      aliases: [
        "外部记忆 API",
        "外部记忆接口",
        "MCP 桥接",
        "Streamable HTTP MCP",
        "Streamable HTTP",
        "MCP",
        "mcp",
        "API Key",
        "写入限流",
        "default_write_limit_rpm",
        "OpenAPI",
        "openapi",
        "Harness 协作规则",
        "Harness 记忆协作规则",
        "AGENTS.md",
        "CLAUDE.md",
        "同步监听状态",
        "reconcile",
        "密钥管理",
        "审计日志",
        "memory_mcp_server",
        "external_api",
        "回环接口",
      ],
      priority: 24,
    },
    {
      key: "maintenance.repair_proactive_identity",
      kind: "action",
      viewId: "migrate",
      focusTarget: "proactiveIdentityRepairCard",
      title: "主动消息身份与 unknown 记忆无损修复",
      group: "快捷入口 · 维护与迁移",
      desc: "预览、无损修复或逐字节回滚历史主动消息合成会话中的身份归属与未落地 unknown 称呼，绝不删除正常总结。",
      aliases: [
        "主动消息修复",
        "主动消息身份",
        "unknown修复",
        "unknown记忆",
        "无损修复",
        "身份归属修复",
        "合成会话修复",
        "proactive",
        "unknown",
        "repair_proactive_identity",
        "repair-proactive-identity",
        "一键回滚",
      ],
      priority: 22,
    },
    {
      key: "maintenance.backups",
      kind: "action",
      viewId: "migrate",
      focusTarget: "backupManagerCard",
      title: "自动备份与滚动备份管理",
      group: "快捷入口 · 维护与迁移",
      desc: "查看版本升级、迁移前与每日滚动一致性快照，支持在线调优配额与保留天数、一键立即备份、PRAGMA integrity_check 完整性校验与安全删除。",
      aliases: [
        "自动备份",
        "滚动备份管理",
        "滚动备份",
        "版本备份",
        "版本快照",
        "快照备份",
        "备份管理",
        "立即备份",
        "迁移前备份",
        "备份校验",
        "每日备份",
        "每日自动备份",
        "每日自动滚动备份",
        "backup",
        "backups",
        "snapshot",
      ],
      priority: 25,
    },
    {
      key: "maintenance.backup_quota",
      kind: "action",
      viewId: "migrate",
      focusTarget: "backupMaxTotalMbInput",
      title: "滚动备份空间配额与保留策略",
      group: "快捷入口 · 维护与迁移",
      desc: "直接在备份卡片内调整每日自动滚动备份开关、保留天数（1–365 天）与滚动备份空间配额（64–51200 MB，最大 50 GB），支持一键快捷配额预设。",
      aliases: [
        "滚动备份空间配额",
        "备份空间配额",
        "空间配额",
        "备份配额",
        "配额",
        "备份上限",
        "备份容量上限",
        "备份总容量上限",
        "保留天数",
        "备份保留天数",
        "滚动备份保留天数",
        "每日自动备份",
        "每日自动滚动备份",
        "滚动备份",
        "backup_max_total_mb",
        "backup_retention_days",
        "daily_backup_enabled",
        "backup quota",
      ],
      priority: 26,
    },
    {
      key: "maintenance.backup_path",
      kind: "action",
      viewId: "migrate",
      focusTarget: "backupDirInput",
      title: "自动备份保存目录与自定义路径",
      group: "快捷入口 · 维护与迁移",
      desc: "将自动版本与每日滚动备份保存到其他本地磁盘目录（留空使用默认 backups/），实时展示目标磁盘剩余空间并支持一键恢复默认目录。",
      aliases: [
        "自动备份保存目录",
        "备份路径",
        "备份目录",
        "自定义备份路径",
        "备份保存路径",
        "备份位置",
        "换盘备份",
        "backup_dir",
        "backup path",
      ],
      priority: 26,
    },
    {
      key: "maintenance.shadow_embedding",
      kind: "action",
      viewId: "migrate",
      focusTarget: "shadowEmbeddingCard",
      title: "影子索引重建与 Embedding 模型指纹",
      group: "快捷入口 · 维护与迁移",
      desc: "查看活跃与实时 Embedding Provider/模型/维度指纹，识别同维度换模型并执行限速断点续建、增量重放与 ≤ 2% 失败率原子切库。",
      aliases: [
        "影子索引",
        "影子索引重建",
        "影子重建",
        "模型指纹",
        "Embedding 模型指纹",
        "向量重建",
        "换模型",
        "同维换模型",
        "同维度换模型",
        "断点续建",
        "原子切换",
        "shadow",
        "shadow_embedding",
        "shadow-embedding",
        "fingerprint",
        "model_fingerprint_mismatch",
        "embedding",
      ],
      priority: 24,
    },
    {
      key: "appearance.studio",
      kind: "action",
      viewId: "config",
      moduleId: "appearance",
      focusTarget: "studio",
      title: "外观工坊（14 色板 / 密度切换 / 导入导出 / 自定义 CSS）",
      group: "快捷入口 · 外观",
      desc: "保留全部 14 套中国传统色，并支持舒展/紧凑密度切换、主题配置 JSON 导入导出与受控自定义 CSS 实时微调。",
      aliases: [
        "外观工坊",
        "外观定制",
        "主题导入导出",
        "导出主题配置",
        "导入主题配置",
        "appearance studio",
        "studio",
        "wggf",
      ],
      priority: 25,
    },
    {
      key: "appearance.dark_mode",
      kind: "action",
      viewId: "config",
      moduleId: "appearance",
      focusTarget: "themeToggle",
      inlineControl: "dark_mode",
      intent: { page: "legacy", view: "config", action: "toggle-theme", target: { moduleId: "appearance" } },
      title: "深色 / 浅色主题模式切换",
      group: "快捷入口 · 外观",
      desc: "在深色模式与护眼浅色模式间即时切换，跨控制台与「她记得的人」人物页同步生效。",
      aliases: ["深色模式", "浅色模式", "深浅色切换", "暗黑模式", "护眼浅色", "夜间模式", "日间模式", "dark mode", "light mode", "dark_mode", "ssms", "qsms"],
      priority: 24,
    },
    {
      key: "appearance.density",
      kind: "action",
      viewId: "config",
      moduleId: "appearance",
      focusTarget: "density",
      inlineControl: "density",
      intent: { page: "legacy", view: "config", action: "toggle-density", target: { moduleId: "appearance" } },
      title: "界面密度切换（舒展 / 紧凑）",
      group: "外观工坊",
      desc: "在舒展（默认）与紧凑密度模式间即时切换，跨控制台与「她记得的人」人物页同步持久化。",
      aliases: ["紧凑密度", "舒展密度", "密度切换", "紧凑模式", "舒展模式", "density", "compact", "comfortable", "jcmd", "mdqh"],
      priority: 22,
    },
    {
      key: "appearance.custom_css",
      kind: "action",
      viewId: "config",
      moduleId: "appearance",
      focusTarget: "custom_css",
      title: "进阶自定义 CSS 微调框",
      group: "外观工坊",
      desc: "通过安全清洗的 <style id=\"mcCustomUserCss\"> 实时预览自定义样式，自动拦截 @import / javascript: / expression() 并支持一键清空。",
      aliases: ["自定义 CSS", "自定义样式", "CSS 微调", "样式覆盖", "custom css", "custom_css", "zdycss"],
      priority: 22,
    },
    {
      key: "brand-icon.customize",
      kind: "action",
      viewId: "config",
      moduleId: "appearance",
      focusTarget: "brand-icon",
      title: "自定义面板图标（左上角品牌图标）",
      group: "快捷入口 · 外观",
      desc: "上传并裁剪「记忆面板」与「她记得的人」左上角品牌图标，支持双预览与一键恢复默认。",
      aliases: ["自定义面板图标", "品牌图标", "自定义图标", "左上角图标", "更换图标", "面板图标", "图标裁剪", "logo", "favicon", "brand-icon", "pptb", "zdytb"],
      priority: 20,
    },
    {
      key: "migrate.export",
      kind: "action",
      viewId: "migrate",
      focusTarget: "portableExportBtn",
      title: "导出可移植记忆数据（JSONL）",
      group: "快捷入口 · 维护与迁移",
      desc: "一键导出记忆、身份、关系、时间线与 ACL 为 UTF-8 JSONL 备份文件。",
      aliases: ["导出", "导出记忆", "备份记忆", "jsonl", "可移植数据", "export"],
      priority: 14,
    },
    {
      key: "migrate.import",
      kind: "action",
      viewId: "migrate",
      focusTarget: "portablePath",
      title: "导入 JSONL 记忆数据",
      group: "快捷入口 · 维护与迁移",
      desc: "预览并导入允许目录内的可移植 JSONL 备份文件。",
      aliases: ["导入", "导入记忆", "导入jsonl", "恢复备份", "import"],
      priority: 12,
    },
    {
      key: "migrate.livingmemory",
      kind: "action",
      viewId: "migrate",
      focusTarget: "lmPath",
      title: "LivingMemory 旧库预览与迁移",
      group: "快捷入口 · 维护与迁移",
      desc: "扫描或指定 LivingMemory 数据库路径，预览可导入数量、直接绑定 global/孤儿记忆并执行迁移或内容修复。",
      aliases: ["livingmemory", "旧库迁移", "旧版迁移", "导入旧库", "内容修复"],
      priority: 14,
    },
    {
      key: "maintenance.livingmemory_orphan_claim",
      kind: "action",
      viewId: "migrate",
      focusTarget: "livingMemoryOrphanCard",
      title: "LivingMemory 孤儿与全局记忆一键认领",
      group: "快捷入口 · 维护与迁移",
      desc: "体检未归属的 global / unknown 旧库记忆，先预览影响再一键认领到指定私聊，支持自动备份与按批次无损撤销。",
      aliases: [
        "孤儿记忆",
        "global记忆",
        "全局记忆",
        "认领记忆",
        "一键认领",
        "撤销认领",
        "livingmemory认领",
        "livingmemory-orphans",
        "unknown孤儿",
      ],
      priority: 20,
    },
    {
      key: "migrate.maintenance",
      kind: "action",
      viewId: "migrate",
      focusTarget: "maintenanceBtn",
      title: "手动运行维护检查",
      group: "快捷入口 · 维护与迁移",
      desc: "修复索引、刷新统计并整理数据库状态。",
      aliases: ["运行维护", "维护检查", "修复索引", "手动维护"],
      priority: 10,
    },
    {
      key: "migrate.audit",
      kind: "action",
      viewId: "migrate",
      focusTarget: "auditPreviewBtn",
      title: "可回滚记忆审计（预览 / 应用 / 回滚）",
      group: "快捷入口 · 维护与迁移",
      desc: "生成证据约束的审计预览，确认后应用，已应用批次支持随时回滚。",
      aliases: ["记忆审计", "审计预览", "回滚", "audit", "rollback"],
      priority: 10,
    },
    {
      key: "migrate.clear_all",
      kind: "action",
      viewId: "migrate",
      focusTarget: "clearAllBtn",
      title: "清空全部记忆（先自动备份）",
      group: "快捷入口 · 维护与迁移",
      desc: "清空前自动备份数据库，再删除记忆、权限规则、时间线、关系、身份与注入日志。",
      aliases: ["清空记忆", "清空全部记忆", "重置记忆", "删库", "clear_all"],
      priority: 8,
    },
    {
      key: "acl.window",
      kind: "action",
      viewId: "acl",
      focusTarget: "aclPickerSearch",
      intent: { page: "legacy", view: "acl", submode: "window", target: {} },
      title: "权限拓扑 · 单窗口策略配置",
      group: "快捷入口 · 权限拓扑",
      desc: "按单个私聊或群聊窗口管理可读来源、分享范围与快捷隔离策略。",
      aliases: ["单窗口策略", "窗口策略", "群聊隔离", "单窗口权限", "隔离", "acl.window"],
      priority: 11,
    },
    {
      key: "acl.matrix",
      kind: "action",
      viewId: "acl",
      focusTarget: "aclMxSearch",
      intent: { page: "legacy", view: "acl", submode: "matrix", target: {} },
      title: "跨窗口授权矩阵与全局自检器",
      group: "快捷入口 · 权限拓扑",
      desc: "直接切换到全局跨窗口授权矩阵视图并聚焦矩阵搜索框，排查任意两窗口读写权限。",
      aliases: ["授权矩阵", "跨窗口授权矩阵", "ACL 矩阵", "权限矩阵", "权限拓扑", "跨窗口权限", "全局矩阵", "acl", "acl.matrix"],
      priority: 14,
    },
    {
      key: "acl.scope",
      kind: "action",
      viewId: "acl",
      focusTarget: "aclScopeSave",
      title: "私聊 / 群聊范围快捷开关",
      group: "快捷入口 · 权限拓扑",
      desc: "集中开关私聊与群聊的捕获、召回及参与拓扑能力，关闭不删除已有记忆。",
      aliases: ["范围开关", "私聊开关", "群聊开关", "范围控制", "scope_control"],
      priority: 10,
    },
    {
      key: "chatimport.start",
      kind: "action",
      viewId: "chatimport",
      focusTarget: "chatImportPrimaryCard",
      title: "历史聊天记录导入（QQ / Telegram / 文件）",
      group: "快捷入口 · 导入",
      desc: "从 QQ 历史记录、Telegram Desktop result.json 或本地白名单文件导入并自动整理为长期记忆。",
      aliases: ["qq导入", "telegram导入", "result.json", "导入聊天", "聊天记录", "文件导入", "本地直读", "分片上传", "chatimport"],
      priority: 10,
    },
    {
      key: "chatimport.telegram",
      kind: "action",
      viewId: "chatimport",
      focusTarget: "fileDrop",
      intent: { page: "legacy", view: "chatimport", submode: "file", target: {} },
      title: "Telegram 聊天记录文件导入（result.json 分片上传）",
      group: "快捷入口 · 导入",
      desc: "直达历史聊天导入的文件上传页，支持 Telegram Desktop result.json 分片上传与多会话选择。",
      aliases: ["Telegram 导入", "Telegram 文件导入", "result.json", "tg导入", "分片上传", "聊天文件导入", "chatimport.telegram"],
      priority: 12,
    },
    {
      key: "microscope.test",
      kind: "action",
      viewId: "microscope",
      focusTarget: "microConsoleCard",
      title: "召回显微镜（召回测试）",
      group: "快捷入口 · 洞察",
      desc: "输入模拟问句，实时查看分路瀑布图、各通道召回分数拆解、精排结果与最终注入上下文。",
      aliases: [
        "召回测试",
        "召回显微镜",
        "显微镜",
        "调试召回",
        "分路瀑布图",
        "瀑布图",
        "分数拆解",
        "召回追踪",
        "召回分数",
        "评分拆解",
        "waterfall",
        "recall_trace",
        "microscope",
      ],
      priority: 10,
    },
    {
      key: "core.manage",
      kind: "action",
      viewId: "core",
      focusTarget: "coreManageCard",
      title: "核心记忆（新建 / 提炼）",
      group: "快捷入口 · 记忆库",
      desc: "新建、编辑或一键提炼常驻核心记忆块（规则、边界、偏好与稳定事实）。",
      aliases: ["新建核心记忆", "提炼核心记忆", "常驻记忆", "core_memory"],
      priority: 10,
    },
    {
      key: "people.panel",
      kind: "page",
      href: "./people.html",
      viewId: "",
      focusTarget: "",
      title: "她记得的人（人物面板）",
      group: "快捷入口 · 页面",
      desc: "返回默认人物首页，浏览每位联系人分量、称呼、关系与刻骨记忆。",
      aliases: ["她记得的人", "人物面板", "返回首页", "人物页", "people"],
      priority: -2,
    },
    {
      key: "overview.readiness",
      kind: "action",
      viewId: "overview",
      focusTarget: "mcReadinessBar",
      title: "3 步就绪自检与就绪状态条（显示 / 恢复）",
      group: "快捷入口 · 总览",
      desc: "恢复并展开总览顶部「记忆系统已就绪」自检状态条，检查总结模型、向量检索与陪伴联动状态。",
      aliases: [
        "3 步就绪自检",
        "就绪自检",
        "记忆系统已就绪",
        "恢复状态条",
        "显示就绪状态条",
        "隐藏状态条",
        "就绪状态条",
        "状态条",
        "界面漫游",
        "界面导览",
        "30 秒界面导览",
        "重新开启导览",
        "新手引导",
        "CompanionTour",
        "术语速查",
      ],
      priority: 16,
    },
    {
      key: "overview.tour",
      kind: "action",
      viewId: "overview",
      focusTarget: "mcStartTourBtn",
      title: "重新开启 30 秒界面导览",
      group: "快捷入口 · 总览",
      desc: "跳转到总览并重新启动 30 秒交互式界面导览（若状态条已隐藏将临时显示供引导）。",
      aliases: [
        "重新开启 30 秒界面导览",
        "重新开启导览",
        "30 秒界面导览",
        "界面导览",
        "界面漫游",
        "新手导览",
        "恢复状态条",
        "显示就绪状态条",
        "CompanionTour",
      ],
      priority: 15,
    },
    {
      key: "people.merge_legacy_bots",
      kind: "page",
      href: "./people.html?action=merge-legacy-bots",
      viewId: "",
      focusTarget: "mergeLegacyBotsBtn",
      intent: { page: "people", view: "people", action: "merge-legacy-bots", target: {} },
      title: "合并历史 Bot 来源 / 清理幽灵人物与空来源",
      group: "快捷入口 · 她记得的人",
      desc: "前往人物页将历史空来源或旧版 self 归属安全合并到当前机器人，并清理无记忆幽灵人物记录。",
      aliases: ["合并历史来源", "合并空来源", "清理空来源", "幽灵人物", "幽灵人物清理", "归并旧版来源", "未归属历史记录", "self来源", "merge_legacy_bots", "hblsl", "ylrw"],
      priority: 20,
    },
  ];

  const dynamicPanelEntryMap = new Map();
  let panelSearchRegistryVersion = 0;
  let lastExternalEntriesSig = "";

  function syncExternalPanelSearchEntries() {
    try {
      if (!globalRoot || typeof globalRoot !== "object") return;
      if (Array.isArray(globalRoot.__MC_PANEL_SEARCH_QUEUE__) && globalRoot.__MC_PANEL_SEARCH_QUEUE__.length) {
        const pending = globalRoot.__MC_PANEL_SEARCH_QUEUE__.splice(0);
        registerPanelSearchEntries(pending);
      }
      if (Array.isArray(globalRoot.__MC_PANEL_SEARCH_ENTRIES__) && globalRoot.__MC_PANEL_SEARCH_ENTRIES__.length) {
        const arr = globalRoot.__MC_PANEL_SEARCH_ENTRIES__;
        const sig = arr
          .map((e) => (e && typeof e === "object" ? String(e.key || e.viewId || e.view || e.title || "") + "|" + String(e.href || "") : ""))
          .join(";;");
        if (sig !== lastExternalEntriesSig) {
          lastExternalEntriesSig = sig;
          registerPanelSearchEntries(arr);
        }
      }
    } catch (error) { /* 忽略非浏览器环境 */ }
  }

  function toStringList(value) {
    if (!value) return [];
    if (Array.isArray(value)) {
      const out = [];
      for (let i = 0; i < value.length; i += 1) {
        const s = String(value[i] ?? "").trim();
        if (s) out.push(s);
      }
      return out;
    }
    if (typeof value === "string") {
      return value
        .split(/[\n,，/]+/)
        .map((s) => s.trim())
        .filter(Boolean);
    }
    return [];
  }

  function mergeUniqueStrings(base, extra) {
    const out = [];
    const seen = new Set();
    const lists = [base, extra];
    for (let l = 0; l < lists.length; l += 1) {
      const arr = lists[l];
      if (!Array.isArray(arr)) continue;
      for (let i = 0; i < arr.length; i += 1) {
        const s = String(arr[i] ?? "").trim();
        if (!s) continue;
        const low = s.toLowerCase();
        if (seen.has(low)) continue;
        seen.add(low);
        out.push(s);
      }
    }
    return out;
  }

  function panelEntryDedupeKey(entry) {
    if (entry.kind === "view" && entry.viewId) return "view:" + entry.viewId;
    return (entry.kind || "action") + ":" + (entry.key || entry.viewId || entry.title);
  }

  function normalizePanelSearchEntry(raw) {
    if (!raw || typeof raw !== "object") return null;
    const rawKind = String(raw.kind || "").trim().toLowerCase();
    const viewId = String(raw.viewId || raw.view || raw.view_id || (rawKind === "view" ? raw.id : "") || "").trim();
    const focusTarget = String(raw.focusTarget || raw.focus || raw.focus_target || raw.target || "").trim();
    const moduleId = String(raw.moduleId || raw.module || "").trim();
    const href = String(raw.href || raw.url || "").trim();
    const kind = rawKind || (href && !viewId ? "page" : focusTarget ? "action" : viewId ? "view" : "action");
    const title = String(raw.title || raw.label || raw.navLabel || raw.name || viewId || raw.key || raw.id || "").trim();
    if (!title) return null;
    const key =
      String(raw.key || raw.id || "").trim() ||
      (kind === "view" && viewId ? viewId : viewId ? viewId + (focusTarget ? "." + focusTarget : "") : title);
    const navLabel = String(raw.navLabel || raw.nav_label || "").trim();
    const group =
      String(raw.group || "").trim() ||
      (kind === "view" ? "面板视图" : kind === "page" ? "快捷入口 · 页面" : "快捷入口");
    const desc = String(raw.desc || raw.description || raw.hint || raw.subtitle || "").trim();
    const eyebrow = String(raw.eyebrow || "").trim();
    const aliases = mergeUniqueStrings(
      toStringList(raw.aliases),
      toStringList(raw.keywords)
        .concat(toStringList(raw.tags))
        .concat(toStringList(raw.pinyin))
        .concat([navLabel, eyebrow, viewId, moduleId].filter(Boolean))
    );
    const priority = Number.isFinite(Number(raw.priority)) ? Number(raw.priority) : kind === "view" ? -2 : 10;
    const queryParams =
      raw.queryParams && typeof raw.queryParams === "object"
        ? Object.assign({}, raw.queryParams)
        : raw.viewOptions && typeof raw.viewOptions === "object"
        ? Object.assign({}, raw.viewOptions)
        : null;
    return {
      key,
      kind,
      viewId,
      moduleId,
      focusTarget,
      href,
      title,
      navLabel,
      group,
      desc,
      aliases,
      priority,
      queryParams,
      atlasDefaultKey: String(raw.atlasDefaultKey || raw.atlas_default_key || "").trim(),
      inlineControl: String(raw.inlineControl || raw.inline_control || "").trim(),
      intent: raw.intent && typeof raw.intent === "object" ? Object.assign({}, raw.intent) : null,
    };
  }

  function clonePanelSearchEntry(entry) {
    return {
      key: entry.key,
      kind: entry.kind,
      viewId: entry.viewId || "",
      moduleId: entry.moduleId || "",
      focusTarget: entry.focusTarget || "",
      href: entry.href || "",
      title: entry.title,
      navLabel: entry.navLabel || "",
      group: entry.group,
      desc: entry.desc || "",
      aliases: Array.isArray(entry.aliases) ? entry.aliases.slice() : [],
      priority: entry.priority,
      queryParams: entry.queryParams ? Object.assign({}, entry.queryParams) : null,
      atlasDefaultKey: entry.atlasDefaultKey || "",
      inlineControl: entry.inlineControl || "",
      intent: entry.intent && typeof entry.intent === "object" ? Object.assign({}, entry.intent) : null,
    };
  }

  function mergePanelSearchEntry(existing, incoming) {
    return {
      key: incoming.key || existing.key,
      kind: incoming.kind || existing.kind,
      viewId: incoming.viewId || existing.viewId || "",
      moduleId: incoming.moduleId || existing.moduleId || "",
      focusTarget: incoming.focusTarget !== "" ? incoming.focusTarget : existing.focusTarget || "",
      href: incoming.href || existing.href || "",
      title: incoming.title || existing.title,
      navLabel: incoming.navLabel || existing.navLabel || "",
      group: incoming.group || existing.group,
      desc: incoming.desc || existing.desc || "",
      aliases: mergeUniqueStrings(existing.aliases, incoming.aliases),
      priority: Number.isFinite(incoming.priority) ? incoming.priority : existing.priority,
      queryParams: incoming.queryParams
        ? Object.assign({}, existing.queryParams || {}, incoming.queryParams)
        : existing.queryParams
        ? Object.assign({}, existing.queryParams)
        : null,
      atlasDefaultKey: incoming.atlasDefaultKey || existing.atlasDefaultKey || "",
      inlineControl: incoming.inlineControl || existing.inlineControl || "",
      intent: incoming.intent && typeof incoming.intent === "object"
        ? Object.assign({}, incoming.intent)
        : existing.intent && typeof existing.intent === "object"
        ? Object.assign({}, existing.intent)
        : null,
    };
  }

  function registerPanelSearchEntries(entries) {
    const list = Array.isArray(entries) ? entries : entries ? [entries] : [];
    let changed = 0;
    for (let i = 0; i < list.length; i += 1) {
      const normalized = normalizePanelSearchEntry(list[i]);
      if (!normalized) continue;
      const dedupeKey = panelEntryDedupeKey(normalized);
      if (dynamicPanelEntryMap.has(dedupeKey)) {
        dynamicPanelEntryMap.set(dedupeKey, mergePanelSearchEntry(dynamicPanelEntryMap.get(dedupeKey), normalized));
      } else {
        dynamicPanelEntryMap.set(dedupeKey, normalized);
      }
      changed += 1;
    }
    if (changed > 0) {
      panelSearchRegistryVersion += 1;
      try {
        if (globalRoot && typeof globalRoot.dispatchEvent === "function" && typeof CustomEvent === "function") {
          globalRoot.dispatchEvent(
            new CustomEvent("mc:search-registry-updated", { detail: { version: panelSearchRegistryVersion } })
          );
        }
      } catch (error) { /* 忽略非浏览器环境 */ }
    }
    return panelSearchRegistryVersion;
  }

  function clearDynamicPanelSearchEntries() {
    lastExternalEntriesSig = "";
    if (dynamicPanelEntryMap.size > 0) {
      dynamicPanelEntryMap.clear();
      panelSearchRegistryVersion += 1;
    }
    return panelSearchRegistryVersion;
  }

  function getPanelSearchRegistryVersion() {
    syncExternalPanelSearchEntries();
    return panelSearchRegistryVersion;
  }

  function getPanelSearchEntries(options) {
    syncExternalPanelSearchEntries();
    const opts = options && typeof options === "object" ? options : {};
    const excludeKeys = new Set(toStringList(opts.excludeKeys).concat(opts.excludeKey ? [String(opts.excludeKey)] : []));
    const allowedKinds = Array.isArray(opts.kinds) && opts.kinds.length ? new Set(opts.kinds) : null;
    const merged = new Map();

    for (let i = 0; i < PANEL_NAV_ENTRIES.length; i += 1) {
      const normalized = normalizePanelSearchEntry(PANEL_NAV_ENTRIES[i]);
      if (!normalized) continue;
      merged.set(panelEntryDedupeKey(normalized), normalized);
    }
    dynamicPanelEntryMap.forEach((entry, dedupeKey) => {
      if (merged.has(dedupeKey)) {
        merged.set(dedupeKey, mergePanelSearchEntry(merged.get(dedupeKey), entry));
      } else {
        merged.set(dedupeKey, entry);
      }
    });

    const out = [];
    merged.forEach((entry) => {
      if (excludeKeys.has(entry.key)) return;
      if (allowedKinds && !allowedKinds.has(entry.kind)) return;
      out.push(clonePanelSearchEntry(entry));
    });
    return out;
  }

  function resolvePanelModuleLabel(moduleId, modSchema, overrides) {
    const id = String(moduleId || "").trim();
    if (overrides && overrides[id]) return String(overrides[id]).trim();
    if (PANEL_MODULE_LABELS[id]) return PANEL_MODULE_LABELS[id];
    const desc = String((modSchema && modSchema.description) || "").trim();
    return desc || id;
  }

  function collectSchemaLeafItems(itemsObj, relPrefix, out) {
    if (!itemsObj || typeof itemsObj !== "object") return;
    const keys = Object.keys(itemsObj);
    for (let i = 0; i < keys.length; i += 1) {
      const key = keys[i];
      const item = itemsObj[key];
      if (!item || typeof item !== "object") continue;
      if (item.invisible === true) continue;
      const relKey = relPrefix ? relPrefix + "." + key : key;
      if (item.type === "object" && item.items && typeof item.items === "object") {
        collectSchemaLeafItems(item.items, relKey, out);
      } else {
        out.push({ fieldKey: relKey, leafName: key, item });
      }
    }
  }

  /**
   * 统一构建 Ctrl+K 全局搜索目录（legacy.html 与 people.html 共享单一实现）。
   * 递归遍历 _conf_schema.json 任意层级叶节点，自动合并 PANEL_MODULE_LABELS、
   * PANEL_FIELD_ALIASES、PANEL_PERF_PARAM_ALIASES 与统一视图/功能注册表。
   */
  function buildUnifiedSearchCatalog(options) {
    const opts = options && typeof options === "object" ? options : {};
    const schema = opts.schema && typeof opts.schema === "object" ? opts.schema : {};
    const moduleLabels = opts.moduleLabels && typeof opts.moduleLabels === "object" ? opts.moduleLabels : null;
    const fieldAliasesMap = opts.fieldAliases && typeof opts.fieldAliases === "object" ? opts.fieldAliases : null;
    const perfAliasesMap =
      opts.perfParamAliases && typeof opts.perfParamAliases === "object"
        ? opts.perfParamAliases
        : PANEL_PERF_PARAM_ALIASES;
    const optionLabelsMap = opts.optionLabels && typeof opts.optionLabels === "object" ? opts.optionLabels : null;
    const choiceCardsMap = opts.choiceCards && typeof opts.choiceCards === "object" ? opts.choiceCards : null;
    const isCommonField = typeof opts.isCommonField === "function" ? opts.isCommonField : null;
    const isLockedField = typeof opts.isLockedField === "function" ? opts.isLockedField : null;
    const fieldPriority = typeof opts.fieldPriority === "function" ? opts.fieldPriority : null;
    const perfFieldGroup = typeof opts.perfFieldGroup === "function" ? opts.perfFieldGroup : null;

    const catalog = [];
    const moduleIds = Object.keys(schema);
    let fieldCount = 0;

    for (let m = 0; m < moduleIds.length; m += 1) {
      const moduleId = moduleIds[m];
      const modSchema = schema[moduleId] || {};
      if (modSchema.invisible === true) continue;
      const modLabel = resolvePanelModuleLabel(moduleId, modSchema, moduleLabels);
      const rawHint = String(modSchema.hint || "").trim();
      const rawDesc = String(modSchema.description || "").trim();
      const modSub = rawHint || (rawDesc && rawDesc !== modLabel ? rawDesc : "");
      const itemsObj = modSchema.items && typeof modSchema.items === "object" ? modSchema.items : {};
      const leafList = [];
      collectSchemaLeafItems(itemsObj, "", leafList);

      const modAliases = [moduleId];
      if (rawDesc && rawDesc !== modLabel) modAliases.push(rawDesc);

      catalog.push({
        kind: "module",
        moduleId,
        moduleLabel: modLabel,
        fieldKey: "",
        title: modLabel,
        group: "模块配置",
        desc: modSub || "包含 " + leafList.length + " 个配置项",
        key: moduleId,
        aliases: modAliases,
        fieldCount: leafList.length,
        isAdvanced: false,
        locked: false,
        priority: 22,
      });

      for (let f = 0; f < leafList.length; f += 1) {
        const leaf = leafList[f];
        const fieldKey = leaf.fieldKey;
        const item = leaf.item || {};
        fieldCount += 1;
        const fullKey = moduleId + "." + fieldKey;
        const title = String(item.description || "").trim() || fieldKey;
        const hint = String(item.hint || "").trim();
        const isAdvanced = isCommonField ? !isCommonField(moduleId, fieldKey, itemsObj) : false;
        const locked = isLockedField ? Boolean(isLockedField(moduleId, fieldKey)) : false;
        const rawOpts = Array.isArray(item.options) ? item.options : Array.isArray(item.enum) ? item.enum : [];
        const optLabelMap = optionLabelsMap && optionLabelsMap[fullKey] ? optionLabelsMap[fullKey] : null;
        const choiceMap = choiceCardsMap && choiceCardsMap[fullKey] ? choiceCardsMap[fullKey] : null;
        const perfAliases = perfAliasesMap && perfAliasesMap[fullKey] ? perfAliasesMap[fullKey] : null;
        const sharedFieldAliases = PANEL_FIELD_ALIASES[fullKey] || null;
        const customFieldAliases = fieldAliasesMap && fieldAliasesMap[fullKey] ? fieldAliasesMap[fullKey] : null;

        let aliases = [moduleId, fieldKey, fullKey];
        if (leaf.leafName && leaf.leafName !== fieldKey) aliases.push(leaf.leafName);
        for (let o = 0; o < rawOpts.length; o += 1) {
          const optStr = String(rawOpts[o]);
          aliases.push(optStr);
          if (optLabelMap && optLabelMap[optStr]) aliases.push(optLabelMap[optStr]);
          if (choiceMap && choiceMap[optStr]) {
            if (choiceMap[optStr].title) aliases.push(choiceMap[optStr].title);
            if (choiceMap[optStr].tag) aliases.push(choiceMap[optStr].tag);
            if (choiceMap[optStr].desc) aliases.push(choiceMap[optStr].desc);
          }
        }
        aliases = mergeUniqueStrings(
          aliases,
          (perfAliases || []).concat(sharedFieldAliases || []).concat(customFieldAliases || [])
        );

        const isPerf = Boolean(perfAliases);
        const isPerfProfile = fullKey === "performance.profile";
        const hotReload = !RESTART_REQUIRED_CONFIG_KEYS.has(fullKey);
        const computedPriority = fieldPriority
          ? fieldPriority({ isPerf, isAdvanced, moduleId, fieldKey, fullKey })
          : isPerf || isPerfProfile
          ? 14
          : isAdvanced
          ? 0
          : 12;

        catalog.push({
          kind: "field",
          moduleId,
          moduleLabel: modLabel,
          fieldKey,
          perfParamKey: isPerf ? fullKey : "",
          redirectView: isPerfProfile ? "performance" : "",
          focusTarget: isPerfProfile ? "perfTierGrid" : "",
          title,
          group: isPerf && perfFieldGroup ? perfFieldGroup(modLabel) : modLabel,
          desc: hint,
          key: fullKey,
          aliases,
          isAdvanced,
          locked,
          hotReload,
          priority: computedPriority,
        });
      }
    }

    const sharedEntries = Array.isArray(opts.sharedEntries)
      ? opts.sharedEntries
      : getPanelSearchEntries();
    const viewEntryMap = new Map();
    const extraEntryMap = new Map();

    for (let s = 0; s < sharedEntries.length; s += 1) {
      const entry = sharedEntries[s];
      if (!entry || !entry.title) continue;
      const item = {
        kind: entry.kind || "action",
        href: entry.href || "",
        viewId: entry.viewId || "",
        focusTarget: entry.focusTarget || "",
        queryParams: entry.queryParams ? Object.assign({}, entry.queryParams) : null,
        moduleId: entry.moduleId || "",
        moduleLabel: entry.group,
        fieldKey: "",
        title: entry.title,
        group: entry.group,
        desc: entry.desc || "",
        key: entry.key || entry.viewId || entry.title,
        aliases: Array.isArray(entry.aliases) ? entry.aliases.slice() : [],
        isAdvanced: false,
        locked: false,
        atlasDefaultKey: entry.atlasDefaultKey || "",
        inlineControl: entry.inlineControl || "",
        intent: entry.intent && typeof entry.intent === "object" ? Object.assign({}, entry.intent) : null,
        priority: entry.priority != null ? entry.priority : entry.kind === "view" ? -4 : 10,
      };
      if (item.kind === "view" && item.viewId) {
        viewEntryMap.set(item.viewId, item);
      } else {
        extraEntryMap.set(item.kind + ":" + item.key, item);
      }
    }

    if (opts.includeSharedInCatalog !== false) {
      extraEntryMap.forEach((item) => catalog.push(item));
      viewEntryMap.forEach((item) => catalog.push(item));
    }

    if (Array.isArray(opts.extraItems) && opts.extraItems.length) {
      for (let i = 0; i < opts.extraItems.length; i += 1) {
        if (opts.extraItems[i]) catalog.push(opts.extraItems[i]);
      }
    }

    return {
      catalog,
      moduleCount: moduleIds.length,
      fieldCount,
      viewEntryMap,
      extraEntryMap,
    };
  }

  const SCHEMA_DUPLICATE_KEY_CANONICAL_MAP = Object.freeze({
    "maintenance.memory_decay_scan_limit": "maintenance_decay.memory_decay_scan_limit",
    "maintenance.memory_decay_include_bot_self": "maintenance_decay.memory_decay_include_bot_self",
  });

  const RESTART_REQUIRED_CONFIG_KEYS = new Set([
    "external_api.enabled",
    "external_api.listen_host",
    "external_api.listen_port",
    "external_api.allow_remote",
    "startup.background_grace_seconds",
  ]);

  const ATLAS_CORE_SEARCH_KEYS = Object.freeze([
    "atlas.overview",
    "atlas.vector_space",
    "atlas.graph",
    "atlas.probe",
    "atlas.timeline",
    "atlas.postcard",
    "atlas.perf_tuning",
  ]);

  function getAtlasSearchEntries(options) {
    const opts = options && typeof options === "object" ? options : {};
    const includePerf = opts.includePerf !== false;
    const allowed = new Set(includePerf ? ATLAS_CORE_SEARCH_KEYS : ATLAS_CORE_SEARCH_KEYS.slice(0, 6));
    const out = [];
    for (let i = 0; i < PANEL_NAV_ENTRIES.length; i += 1) {
      const entry = PANEL_NAV_ENTRIES[i];
      if (!entry || !allowed.has(entry.key)) continue;
      out.push(clonePanelSearchEntry(normalizePanelSearchEntry(entry)));
    }
    return out;
  }

  function deduplicateSearchHits(hits, rawQuery) {
    if (!Array.isArray(hits) || hits.length <= 1) return Array.isArray(hits) ? hits : [];
    const qLow = String(rawQuery || "").trim().toLowerCase();
    const explicitMaintenanceQuery = qLow.startsWith("maintenance.memory_decay_");
    const presentKeys = new Set();
    for (let i = 0; i < hits.length; i += 1) {
      const k = hits[i] && hits[i].item ? String(hits[i].item.key || "") : "";
      if (k) presentKeys.add(k);
    }
    const out = [];
    const seenCanonical = new Set();
    for (let i = 0; i < hits.length; i += 1) {
      const hit = hits[i];
      const item = hit && hit.item;
      if (!item) continue;
      const key = String(item.key || "");
      const canonical = SCHEMA_DUPLICATE_KEY_CANONICAL_MAP[key];
      if (canonical && !explicitMaintenanceQuery) {
        if (presentKeys.has(canonical) || seenCanonical.has(canonical)) {
          continue;
        }
        seenCanonical.add(canonical);
      } else if (key) {
        seenCanonical.add(key);
      }
      out.push(hit);
    }
    return out;
  }

  function parseQueryPrefix(rawQuery) {
    const raw = String(rawQuery || "").trim();
    if (!raw) return { scope: "all", prefix: "", term: "", raw: "" };
    const ch = raw[0];
    if (ch === "#") {
      return { scope: "memory", prefix: "#", term: raw.slice(1).trim(), raw };
    }
    if (ch === "@") {
      return { scope: "person", prefix: "@", term: raw.slice(1).trim(), raw };
    }
    if (ch === ">") {
      return { scope: "action", prefix: ">", term: raw.slice(1).trim(), raw };
    }
    if (ch === "?") {
      return { scope: "config", prefix: "?", term: raw.slice(1).trim(), raw };
    }
    return { scope: "all", prefix: "", term: raw, raw };
  }

  /**
   * 强类型正交 RouteIntent 协议：彻底取代混杂的 focus=focus:timeline 字符串约定，
   * 同时 100% 向下兼容旧深链 URL 参数。
   */
  function normalizeRouteIntent(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const targetSrc = src.target && typeof src.target === "object" ? src.target : {};
    let page = String(src.page || "").trim().toLowerCase();
    let view = String(src.view || src.viewId || "").trim().toLowerCase();
    let submode = String(src.submode || src.tab || "").trim().toLowerCase();
    let dim = String(src.dim || "").trim().toLowerCase();
    let action = String(src.action || src.focusAction || "").trim().toLowerCase();
    const focusRaw = String(src.focus || src.focusTarget || "").trim();

    if (focusRaw) {
      if (focusRaw.startsWith("tab:")) {
        if (!submode) submode = focusRaw.slice(4).trim().toLowerCase();
      } else if (focusRaw.startsWith("dim:")) {
        if (!dim) dim = focusRaw.slice(4).trim().toLowerCase();
        if (!submode && view === "atlas") submode = "vector";
      } else if (focusRaw.startsWith("focus:")) {
        if (!action) action = focusRaw.slice(6).trim().toLowerCase();
      } else if (view === "atlas" && /^(probe|timeline|postcard|defaults|index)$/i.test(focusRaw)) {
        if (!action) action = focusRaw.toLowerCase();
      } else if (view === "acl" && (focusRaw === "aclMxSearch" || focusRaw === "matrix")) {
        if (!submode) submode = "matrix";
      } else if (view === "chatimport" && (focusRaw === "fileDrop" || focusRaw === "file")) {
        if (!submode) submode = "file";
      }
    }

    if (view === "atlas") {
      if (action === "timeline" && !submode) submode = "vector";
      if (
        (targetSrc.memoryId ||
          src.focusMemory ||
          src.memoryId ||
          src.memory_id ||
          targetSrc.geoPlaceId ||
          src.geoPlaceId ||
          src.geo_place_id ||
          targetSrc.placeName ||
          src.placeName ||
          src.place_name) &&
        !submode
      ) {
        submode = "vector";
      }
    }
    if (!page) {
      page = view === "people" || String(src.href || "").startsWith("./people.html") ? "people" : "legacy";
    }
    const target = {
      moduleId: String(targetSrc.moduleId || src.moduleId || src.module || "").trim(),
      fieldKey: String(targetSrc.fieldKey || src.fieldKey || src.field || "").trim(),
      perfKey: String(targetSrc.perfKey || src.perfParamKey || "").trim(),
      atlasDefaultKey: String(targetSrc.atlasDefaultKey || src.atlasDefaultKey || src.setting || "").trim(),
      memoryId: String(targetSrc.memoryId || src.focusMemory || src.memoryId || src.memory_id || "").trim(),
      geoPlaceId: String(targetSrc.geoPlaceId || src.geoPlaceId || src.geo_place_id || "").trim(),
      placeName: String(targetSrc.placeName || src.placeName || src.place_name || "").trim(),
      worldId: String(targetSrc.worldId || src.worldId || src.world_id || "").trim(),
      userId: String(targetSrc.userId || src.focusPerson || src.userId || "").trim(),
      nodeId: String(targetSrc.nodeId || src.focusNode || src.nodeId || "").trim(),
      probeQuery: String(targetSrc.probeQuery || src.probeQuery || "").trim(),
      sourcePlugin: String(targetSrc.sourcePlugin || src.sourcePlugin || "").trim(),
      focusTarget: focusRaw,
    };
    if (target.atlasDefaultKey && view === "atlas" && !action) {
      action = "defaults";
    }
    return { page, view, submode, dim, action, target };
  }

  function serializeRouteIntentToParams(rawIntent) {
    const intent = normalizeRouteIntent(rawIntent);
    const params = {};
    if (intent.page === "people") {
      if (intent.target.userId) params.user_id = intent.target.userId;
      if (intent.action) params.action = intent.action;
      return params;
    }
    if (intent.view) params.view = intent.view;
    if (intent.submode) {
      params.submode = intent.submode;
      if (intent.view === "atlas") params.tab = intent.submode;
    }
    if (intent.dim) params.dim = intent.dim;
    if (intent.action) {
      params.action = intent.action;
      if (intent.view === "atlas" && /^(probe|timeline|postcard|defaults|index)$/.test(intent.action)) {
        params.focus = intent.action;
      }
    }
    if (intent.target.moduleId) params.module = intent.target.moduleId;
    if (intent.target.fieldKey) params.field = intent.target.fieldKey;
    if (intent.target.perfKey) params.focus = "param:" + intent.target.perfKey;
    if (intent.target.atlasDefaultKey) params.setting = intent.target.atlasDefaultKey;
    if (intent.target.memoryId) params.focus_memory = intent.target.memoryId;
    if (intent.target.geoPlaceId) params.geo_place_id = intent.target.geoPlaceId;
    if (intent.target.placeName) params.place_name = intent.target.placeName;
    if (intent.target.worldId) params.world_id = intent.target.worldId;
    if (intent.target.userId) params.focus_person = intent.target.userId;
    if (intent.target.nodeId) params.focus_node = intent.target.nodeId;
    if (intent.target.probeQuery) params.probe = intent.target.probeQuery;
    if (intent.target.sourcePlugin) params.source_plugin = intent.target.sourcePlugin;
    if (!params.focus && intent.target.focusTarget) params.focus = intent.target.focusTarget;
    return params;
  }

  function parseRouteIntentFromUrl(searchStr, hashStr) {
    const out = { view: "", submode: "", dim: "", action: "", focus: "", module: "", field: "", setting: "", focusMemory: "", geoPlaceId: "", placeName: "", worldId: "", focusPerson: "", focusNode: "", probeQuery: "", sourcePlugin: "" };
    try {
      const sp = typeof URLSearchParams === "function" ? new URLSearchParams(String(searchStr || "")) : null;
      const rawHash = String(hashStr || "").trim().replace(/^#\/?/, "");
      const qIdx = rawHash.indexOf("?");
      const head = qIdx >= 0 ? rawHash.slice(0, qIdx) : rawHash;
      const hp = qIdx >= 0 && typeof URLSearchParams === "function" ? new URLSearchParams(rawHash.slice(qIdx + 1)) : null;
      const pick = (k) => String((sp && sp.get(k)) || (hp && hp.get(k)) || "").trim();
      out.view = pick("view") || (/^[a-z0-9_-]+$/i.test(head) ? head : "");
      out.submode = pick("submode") || pick("tab");
      out.dim = pick("dim");
      out.action = pick("action");
      out.focus = pick("focus");
      out.module = pick("module");
      out.field = pick("field");
      out.setting = pick("setting");
      out.focusMemory = pick("focus_memory") || pick("memory_id");
      out.geoPlaceId = pick("geo_place_id") || pick("geoPlaceId");
      out.placeName = pick("place_name") || pick("placeName");
      out.worldId = pick("world_id") || pick("worldId");
      out.focusPerson = pick("focus_person");
      out.focusNode = pick("focus_node");
      out.probeQuery = pick("probe");
      out.sourcePlugin = pick("source_plugin");
    } catch (_) { /* ignore malformed URL */ }
    return normalizeRouteIntent(out);
  }

  // 会话级内存最近搜索（最多 5 条，严守 0 浏览器存储访问以 100% 兼容沙箱 iframe）
  const recentSearchRing = [];
  function recordRecentSearch(entry) {
    if (!entry || typeof entry !== "object") return recentSearchRing.slice();
    const label = String(entry.title || entry.label || entry.query || "").trim();
    const key = String(entry.key || label).trim();
    if (!label || !key) return recentSearchRing.slice();
    const filtered = recentSearchRing.filter((item) => item.key !== key);
    recentSearchRing.length = 0;
    recentSearchRing.push({
      key,
      kind: String(entry.kind || "action"),
      title: label,
      query: String(entry.query || label).trim(),
      group: String(entry.group || "").trim(),
    });
    for (let i = 0; i < Math.min(4, filtered.length); i += 1) {
      recentSearchRing.push(filtered[i]);
    }
    return recentSearchRing.slice();
  }

  function getRecentSearches() {
    return recentSearchRing.slice();
  }

  // 全站统一中文 IME 组合态守卫（含 Safari/WebKit compositionend -> keydown(Enter/Escape) 80ms 宽限窗）
  const IME_POST_COMPOSITION_GRACE_MS = 80;
  function imeNowMs() {
    return typeof performance !== "undefined" && typeof performance.now === "function"
      ? performance.now()
      : Date.now();
  }
  function createImeState() {
    return { composing: false, lastCompositionEndAt: 0 };
  }
  function markImeCompositionStart(state) {
    if (state && typeof state === "object") state.composing = true;
  }
  function markImeCompositionEnd(state) {
    if (!state || typeof state !== "object") return;
    state.composing = false;
    state.lastCompositionEndAt = imeNowMs();
  }
  function isImeComposing(ev, state) {
    if (ev && (ev.isComposing || ev.keyCode === 229 || ev.key === "Process")) return true;
    if (!state) return false;
    if (typeof state === "boolean") return state;
    if (state.composing) return true;
    if (state.lastCompositionEndAt > 0) {
      const key = String((ev && ev.key) || "");
      if (key === "Enter" || key === "Escape") {
        if (imeNowMs() - state.lastCompositionEndAt <= IME_POST_COMPOSITION_GRACE_MS) {
          return true;
        }
        state.lastCompositionEndAt = 0;
      } else if (key) {
        state.lastCompositionEndAt = 0;
      }
    }
    return false;
  }

  // 若扩展视图脚本在 search-engine.js 之前推入了待注册队列或全局条目表，立即消费
  syncExternalPanelSearchEntries();

  return {
    DEFAULT_SYNONYMS,
    PANEL_MODULE_LABELS,
    PANEL_FIELD_ALIASES,
    PANEL_NAV_ENTRIES,
    PANEL_PERF_PARAM_ALIASES,
    ATLAS_CORE_SEARCH_KEYS,
    SCHEMA_DUPLICATE_KEY_CANONICAL_MAP,
    IME_POST_COMPOSITION_GRACE_MS,
    createImeState,
    markImeCompositionStart,
    markImeCompositionEnd,
    isImeComposing,
    getAtlasSearchEntries,
    deduplicateSearchHits,
    parseQueryPrefix,
    normalizeRouteIntent,
    serializeRouteIntentToParams,
    parseRouteIntentFromUrl,
    recordRecentSearch,
    getRecentSearches,
    resolvePanelModuleLabel,
    buildUnifiedSearchCatalog,
    registerPanelSearchEntries,
    getPanelSearchEntries,
    getPanelSearchRegistryVersion,
    clearDynamicPanelSearchEntries,
    escapeHtml,
    normalize,
    compactText,
    bigrams,
    toPinyin,
    editDistance,
    prepare,
    search,
    highlight,
  };
});
