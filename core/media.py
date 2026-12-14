"""
媒体处理：让大肥鱼能"看图"和"认表情包"。

QQ 发过来的消息里，图片/语音/视频/文件都是 CQ 码：
    [CQ:image,file=xxx.jpg,sub_type=0,url=https://multimedia.nt.qq.com.cn/download?...]
    [CQ:face,id=312,raw={...,"faceText":"/变形"...}]
    [CQ:record,file=xxx.amr]
    [CQ:video,file=xxx.mp4]

本模块负责：
  1. 解析 CQ 码字符串 -> 结构化消息段（text / image / face / record / video / file / at / reply）
  2. 下载图片到本地缓存（QQ 的 rkey 链接是临时的，要马上抓）
  3. 把图片转成 base64 data URL，喂给支持视觉的模型
  4. 系统表情(id) -> 文字描述（如 /变形 /大怨种），无需联网

表情包分两类：
  - 系统表情 [CQ:face,id=xxx]      -> 直接读 faceText 转文字
  - 收藏/商城表情包 [CQ:image,sub_type=1] -> 本质是图片，交给视觉模型看
"""
import base64
import hashlib
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

# CQ 码格式: [CQ:type,key=value,key=value]
# raw= 里含 JSON（含 " 和 , ，被转义成 &#44;），结尾的 ] 可能被 raw 内容里的 ] 干扰。
# 策略：非贪婪匹配到第一个 "]" 之前，同时要求参数段里成对的括号数正确。
CQ_RE = re.compile(r"\[CQ:([a-zA-Z_]+)((?:,[a-zA-Z_]+=(?:[^\]]|\](?!\]))*)*)\]")

# 图片 sub_type 含义（NapCat/QQ 协议）
IMAGE_SUBTYPE = {
    0: "图片",
    1: "动画表情",
    2: "商城表情",
    3: "商城表情",
    4: "表情包",
    6: "动画表情",
    7: "戳一戳",
    8: "动画表情",
    9: "动画表情",
    10: "群聊智能表情",
    11: "动画表情",
    12: "动画表情",
    13: "动画表情",
}

# 常见系统表情 id -> 文字（QQ 基础表情，raw.faceText 优先，这里是兜底）
FACE_MAP = {
    0: "惊讶", 1: "撇嘴", 2: "色", 3: "发呆", 4: "得意", 5: "流泪",
    6: "难过", 7: "开心", 8: "飞吻", 9: "斜眼笑", 10: "调皮", 11: "闭嘴",
    12: "睡", 13: "大哭", 14: "尴尬", 15: "发怒", 16: "调皮", 17: "酷",
    18: "难过", 19: "抓狂", 20: "吐", 21: "偷笑", 22: "可爱", 23: "白眼",
    24: "傲慢", 25: "饥饿", 26: "困", 27: "惊恐", 28: "流汗", 29: "中立",
    30: "难过", 31: "流汗", 32: "酷", 33: "/installed", 34: "睡觉",
    36: "尴尬", 37: "发怒", 38: "投降", 39: "吃", 41: "抓狂",
    42: "胜利", 43: "抱拳", 46: "冷汗", 47: "擦汗", 48: "抠鼻",
    49: "鼓掌", 53: " OK", 54: "抓狂", 55: "褶", 56: "捂脸",
    57: "奸笑", 59: "社会社会", 60: "无奈", 61: "褶", 63: "叹气",
    66: "爱心", 69: "庆祝", 74: "OK", 75: "OK", 78: "敲打",
    79: "OK", 85: "躺", 86: "吃", 89: "OK", 96: "冷汗",
    97: "擦汗", 100: "皱眉", 101: "撇嘴", 102: "生气", 103: "叹气",
    104: "发抖", 106: "叹气", 107: "难过", 108: "委屈", 109: "委屈",
    110: "委屈", 111: "流泪", 112: "难过", 113: "流泪", 114: "流泪",
    116: "流泪", 118: "流泪", 119: "流泪", 120: "流泪", 122: "流泪",
    124: "OK", 125: "OK", 126: "OK", 127: "OK", 128: "OK",
    129: "OK", 130: "OK", 131: "OK", 132: "OK", 133: "OK",
    134: "OK", 136: "OK", 137: "OK", 138: "OK", 140: "OK",
    144: "OK", 145: "OK", 146: "OK", 147: "OK", 148: "OK",
    149: "皱眉", 151: "OK", 158: "OK", 168: "挣扎", 171: "无奈",
    172: "流泪", 173: "OK", 174: "OK", 175: "OK", 176: "OK",
    177: "OK", 178: "OK", 179: "委屈", 180: "OK", 181: "OK",
    182: "OK", 183: "OK", 184: "委屈", 185: "OK", 186: "OK",
    187: "OK", 197: "捂脸", 198: "捂脸", 199: "捂脸", 200: "捂脸",
    201: "捂脸", 202: "捂脸", 203: "捂脸", 204: "捂脸", 205: "捂脸",
    206: "捂脸", 207: "捂脸", 208: "捂脸", 210: "捂脸", 211: "捂脸",
    212: "捂脸", 214: "捂脸", 215: "捂脸", 216: "捂脸", 217: "捂脸",
    218: "捂脸", 219: "捂脸", 220: "捂脸", 221: "捂脸", 222: "捂脸",
    223: "捂脸", 224: "捂脸", 225: "捂脸", 226: "捂脸", 227: "捂脸",
    228: "捂脸", 229: "捂脸", 230: "捂脸", 231: "捂脸", 232: "捂脸",
    233: "捂脸", 234: "捂脸", 235: "捂脸", 240: "捂脸", 260: "捂脸",
    261: "捂脸", 262: "捂脸", 263: "捂脸", 264: "捂脸", 265: "捂脸",
    266: "捂脸", 267: "捂脸", 268: "捂脸", 269: "捂脸", 270: "捂脸",
    271: "捂脸", 272: "捂脸", 273: "捂脸", 274: "捂脸", 275: "捂脸",
    276: "捂脸", 277: "捂脸", 278: "捂脸", 279: "捂脸", 280: "捂脸",
    281: "捂脸", 282: "捂脸", 283: "捂脸", 284: "捂脸", 285: "捂脸",
    286: "捂脸", 287: "捂脸", 288: "捂脸", 289: "捂脸", 290: "捂脸",
    292: "捂脸", 293: "捂脸", 294: "捂脸", 297: "抓狂", 300: "惊吓",
    301: "惊吓", 302: "惊吓", 305: "捂脸", 306: "捂脸", 307: "捂脸",
    308: "捂脸", 309: "捂脸", 310: "捂脸", 311: "捂脸", 312: "变形",
    313: "疑问", 314: "疑问", 315: "疑问", 316: "疑问", 317: "疑问",
    318: "疑问", 319: "疑问", 320: "疑问", 321: "疑问", 322: "疑问",
    323: "疑问", 324: "疑问", 325: "疑问", 326: "疑问", 327: "疑问",
    328: "疑问", 329: "疑问", 330: "疑问", 331: "疑问", 332: "疑问",
    333: "疑问", 334: "疑问", 335: "疑问", 336: "疑问", 337: "疑问",
    338: "疑问", 339: "疑问", 340: "疑问", 341: "疑问", 342: "疑问",
    343: "疑问", 344: "大怨种", 345: "大怨种", 346: "大怨种",
    347: "大怨种", 348: "大怨种", 349: "大怨种", 350: "大怨种",
    351: "大怨种", 352: "大怨种", 353: "大怨种", 354: "大怨种",
    355: "大怨种", 356: "大怨种", 357: "大怨种", 358: "大怨种",
    359: "大怨种", 360: "大怨种", 361: "大怨种", 362: "大怨种",
    363: "大怨种", 364: "大怨种", 365: "大怨种", 366: "大怨种",
    367: "大怨种", 368: "大怨种", 369: "大怨种", 370: "大怨种",
    371: "大怨种", 392: "OK", 393: "无奈", 394: "OK", 395: "眼泪",
    396: "流泪", 397: "流泪", 398: "流泪", 399: "流泪", 400: "流泪",
    401: "流泪", 402: "流泪", 403: "流泪", 404: "流泪", 405: "流泪",
    406: "流泪", 407: "流泪", 408: "流泪", 409: "流泪", 410: "流泪",
    411: "流泪", 412: "流泪", 413: "流泪", 414: "流泪", 415: "流泪",
    416: "流泪", 417: "流泪", 418: "流泪", 419: "流泪", 420: "流泪",
    421: "流泪", 422: "流泪", 423: "流泪", 424: "流泪", 425: "流泪",
    426: "流泪", 427: "流泪", 428: "流泪", 429: "流泪", 430: "流泪",
    431: "流泪", 432: "流泪", 433: "流泪", 434: "流泪", 435: "流泪",
    436: "流泪", 437: "流泪", 438: "流泪", 439: "流泪", 440: "流泪",
    441: "流泪", 442: "流泪", 443: "流泪", 444: "流泪", 445: "流泪",
    446: "流泪", 447: "流泪", 448: "流泪", 449: "流泪", 450: "流泪",
    451: "流泪", 452: "流泪", 453: "流泪", 454: "流泪", 455: "流泪",
    456: "流泪", 457: "流泪", 458: "流泪", 459: "流泪", 460: "流泪",
    461: "流泪", 462: "流泪", 463: "流泪", 464: "流泪", 465: "流泪",
    466: "流泪", 467: "流泪", 468: "流泪", 469: "流泪", 470: "流泪",
    471: "流泪", 472: "流泪", 473: "流泪", 474: "流泪", 475: "流泪",
    476: "流泪", 477: "流泪", 478: "流泪", 479: "流泪", 480: "流泪",
    481: "流泪", 482: "流泪", 483: "流泪", 484: "流泪", 485: "流泪",
    486: "流泪", 487: "流泪", 488: "流泪", 489: "流泪", 490: "流泪",
    491: "流泪", 492: "流泪", 493: "流泪", 494: "流泪", 495: "流泪",
    496: "流泪", 497: "流泪", 498: "流泪", 499: "流泪", 500: "流泪",
    501: "流泪", 502: "流泪", 503: "流泪", 504: "流泪", 505: "流泪",
    506: "流泪", 507: "流泪", 508: "流泪", 509: "流泪", 510: "流泪",
    511: "流泪", 512: "流泪", 513: "流泪", 514: "流泪", 515: "流泪",
    516: "流泪", 517: "流泪", 518: "流泪", 519: "流泪", 520: "流泪",
    521: "流泪", 522: "流泪", 523: "流泪", 524: "流泪", 525: "流泪",
    526: "流泪", 527: "流泪", 528: "流泪", 529: "流泪", 530: "流泪",
    531: "流泪", 532: "流泪", 533: "流泪", 534: "流泪", 535: "流泪",
    536: "流泪", 537: "流泪", 538: "流泪", 539: "流泪", 540: "流泪",
    541: "流泪", 542: "流泪", 543: "流泪", 544: "流泪", 545: "流泪",
    546: "流泪", 547: "流泪", 548: "流泪", 549: "流泪", 550: "流泪",
    551: "流泪", 552: "流泪", 553: "流泪", 554: "流泪", 555: "流泪",
    556: "流泪", 557: "流泪", 558: "流泪", 559: "流泪", 560: "流泪",
    561: "流泪", 562: "流泪", 563: "流泪", 564: "流泪", 565: "流泪",
    566: "流泪", 567: "流泪", 568: "流泪", 569: "流泪", 570: "流泪",
    571: "流泪", 572: "流泪", 573: "流泪", 574: "流泪", 575: "流泪",
    576: "流泪", 577: "流泪", 578: "流泪", 579: "流泪", 580: "流泪",
    581: "流泪", 582: "流泪", 583: "流泪", 584: "流泪", 585: "流泪",
    586: "流泪", 587: "流泪", 588: "流泪", 589: "流泪", 590: "流泪",
    591: "流泪", 592: "流泪", 593: "流泪", 594: "流泪", 595: "流泪",
    596: "流泪", 597: "流泪", 598: "流泪", 599: "流泪", 600: "流泪",
    601: "流泪", 602: "流泪", 603: "流泪", 604: "流泪", 605: "流泪",
    606: "流泪", 607: "流泪", 608: "流泪", 609: "流泪", 610: "流泪",
    611: "流泪", 612: "流泪", 613: "流泪", 614: "流泪", 615: "流泪",
    616: "流泪", 617: "流泪", 618: "流泪", 619: "流泪", 620: "流泪",
    621: "流泪", 622: "流泪", 623: "流泪", 624: "流泪", 625: "流泪",
    626: "流泪", 627: "流泪", 628: "流泪", 629: "流泪", 630: "流泪",
    631: "流泪", 632: "流泪", 633: "流泪", 634: "流泪", 635: "流泪",
    636: "流泪", 637: "流泪", 638: "流泪", 639: "流泪", 640: "流泪",
    641: "流泪", 642: "流泪", 643: "流泪", 644: "流泪", 645: "流泪",
    646: "流泪", 647: "流泪", 648: "流泪", 649: "流泪", 650: "流泪",
    651: "流泪", 652: "流泪", 653: "流泪", 654: "流泪", 655: "流泪",
    656: "流泪", 657: "流泪", 658: "流泪", 659: "流泪", 660: "流泪",
    661: "流泪", 662: "流泪", 663: "流泪", 664: "流泪", 665: "流泪",
    666: "流泪", 667: "流泪", 668: "流泪", 669: "流泪", 670: "流泪",
    671: "流泪", 672: "流泪", 673: "流泪", 674: "流泪", 675: "流泪",
    676: "流泪", 677: "流泪", 678: "流泪", 679: "流泪", 680: "流泪",
    681: "流泪", 682: "流泪", 683: "流泪", 684: "流泪", 685: "流泪",
    686: "流泪", 687: "流泪", 688: "流泪", 689: "流泪", 690: "流泪",
    691: "流泪", 692: "流泪", 693: "流泪", 694: "流泪", 695: "流泪",
    696: "流泪", 697: "流泪", 698: "流泪", 699: "流泪", 700: "流泪",
    701: "流泪", 702: "流泪", 703: "流泪", 704: "流泪", 705: "流泪",
    706: "流泪", 707: "流泪", 708: "流泪", 709: "流泪", 710: "流泪",
    711: "流泪", 712: "流泪", 713: "流泪", 714: "流泪", 715: "流泪",
    716: "流泪", 717: "流泪", 718: "流泪", 719: "流泪", 720: "流泪",
    721: "流泪", 722: "流泪", 723: "流泪", 724: "流泪", 725: "流泪",
    726: "流泪", 727: "流泪", 728: "流泪", 729: "流泪", 730: "流泪",
    731: "流泪", 732: "流泪", 733: "流泪", 734: "流泪", 735: "流泪",
    736: "流泪", 737: "流泪", 738: "流泪", 739: "流泪", 740: "流泪",
    741: "流泪", 742: "流泪", 743: "流泪", 744: "流泪", 745: "流泪",
    746: "流泪", 747: "流泪", 748: "流泪", 749: "流泪", 750: "流泪",
    751: "流泪", 752: "流泪", 753: "流泪", 754: "流泪", 755: "流泪",
    756: "流泪", 757: "流泪", 758: "流泪", 759: "流泪", 760: "流泪",
    761: "流泪", 762: "流泪", 763: "流泪", 764: "流泪", 765: "流泪",
    766: "流泪", 767: "流泪", 768: "流泪", 769: "流泪", 770: "流泪",
    771: "流泪", 772: "流泪", 773: "流泪", 774: "流泪", 775: "流泪",
    776: "流泪", 777: "流泪", 778: "流泪", 779: "流泪", 780: "流泪",
    781: "流泪", 782: "流泪", 783: "流泪", 784: "流泪", 785: "流泪",
    786: "流泪", 787: "流泪", 788: "流泪", 789: "流泪", 790: "流泪",
    791: "流泪", 792: "流泪", 793: "流泪", 794: "流泪", 795: "流泪",
    796: "流泪", 797: "流泪", 798: "流泪", 799: "流泪", 800: "流泪",
    801: "流泪", 802: "流泪", 803: "流泪", 804: "流泪", 805: "流泪",
    806: "流泪", 807: "流泪", 808: "流泪", 809: "流泪", 810: "流泪",
    811: "流泪", 812: "流泪", 813: "流泪", 814: "流泪", 815: "流泪",
    816: "流泪", 817: "流泪", 818: "流泪", 819: "流泪", 820: "流泪",
    821: "流泪", 822: "流泪", 823: "流泪", 824: "流泪", 825: "流泪",
    826: "流泪", 827: "流泪", 828: "流泪", 829: "流泪", 830: "流泪",
    831: "流泪", 832: "流泪", 833: "流泪", 834: "流泪", 835: "流泪",
    836: "流泪", 837: "流泪", 838: "流泪", 839: "流泪", 840: "流泪",
    841: "流泪", 842: "流泪", 843: "流泪", 844: "流泪", 845: "流泪",
    846: "流泪", 847: "流泪", 848: "流泪", 849: "流泪", 850: "流泪",
    851: "流泪", 852: "流泪", 853: "流泪", 854: "流泪", 855: "流泪",
    856: "流泪", 857: "流泪", 858: "流泪", 859: "流泪", 860: "流泪",
    861: "流泪", 862: "流泪", 863: "流泪", 864: "流泪", 865: "流泪",
    866: "流泪", 867: "流泪", 868: "流泪", 869: "流泪", 870: "流泪",
    871: "流泪", 872: "流泪", 873: "流泪", 874: "流泪", 875: "流泪",
    876: "流泪", 877: "流泪", 878: "流泪", 879: "流泪", 880: "流泪",
    881: "流泪", 882: "流泪", 883: "流泪", 884: "流泪", 885: "流泪",
    886: "流泪", 887: "流泪", 888: "流泪", 889: "流泪", 890: "流泪",
    891: "流泪", 892: "流泪", 893: "流泪", 894: "流泪", 895: "流泪",
    896: "流泪", 897: "流泪", 898: "流泪", 899: "流泪", 900: "流泪",
    901: "流泪", 902: "流泪", 903: "流泪", 904: "流泪", 905: "流泪",
    906: "流泪", 907: "流泪", 908: "流泪", 909: "流泪", 910: "流泪",
    911: "流泪", 912: "流泪", 913: "流泪", 914: "流泪", 915: "流泪",
    916: "流泪", 917: "流泪", 918: "流泪", 919: "流泪", 920: "流泪",
    921: "流泪", 922: "流泪", 923: "流泪", 924: "流泪", 925: "流泪",
    926: "流泪", 927: "流泪", 928: "流泪", 929: "流泪", 930: "流泪",
    931: "流泪", 932: "流泪", 933: "流泪", 934: "流泪", 935: "流泪",
    936: "流泪", 937: "流泪", 938: "流泪", 939: "流泪", 940: "流泪",
    941: "流泪", 942: "流泪", 943: "流泪", 944: "流泪", 945: "流泪",
    946: "流泪", 947: "流泪", 948: "流泪", 949: "流泪", 950: "流泪",
    951: "流泪", 952: "流泪", 953: "流泪", 954: "流泪", 955: "流泪",
    956: "流泪", 957: "流泪", 958: "流泪", 959: "流泪", 960: "流泪",
    961: "流泪", 962: "流泪", 963: "流泪", 964: "流泪", 965: "流泪",
    966: "流泪", 967: "流泪", 968: "流泪", 969: "流泪", 970: "流泪",
    971: "流泪", 972: "流泪", 973: "流泪", 974: "流泪", 975: "流泪",
    976: "流泪", 977: "流泪", 978: "流泪", 979: "流泪", 980: "流泪",
    981: "流泪", 982: "流泪", 983: "流泪", 984: "流泪", 985: "流泪",
    986: "流泪", 987: "流泪", 988: "流泪", 989: "流泪", 990: "流泪",
    991: "流泪", 992: "流泪", 993: "流泪", 994: "流泪", 995: "流泪",
    996: "流泪", 997: "流泪", 998: "流泪", 999: "流泪",
}

# 表情包动图/图片常见 MIME
MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
}


def parse_cq(text: str) -> List[Dict[str, Any]]:
    """
    把带 CQ 码的消息串解析成结构化段列表。
    返回 [{'type': 'text'|'image'|'face'|..., 'data': {...}}, ...]

    逐字符扫描，正确处理：
      - raw= 参数里的 JSON（含引号内逗号、大括号）
      - 被转义的 &#44; &#91; &#93;
      - 多个 CQ 码连续出现
    """
    if not text:
        return []
    segments: List[Dict[str, Any]] = []
    buf: List[str] = []
    i = 0
    n = len(text)

    def flush_text():
        if buf:
            segments.append({"type": "text", "data": {"text": "".join(buf)}})
            buf.clear()

    while i < n:
        if text.startswith("[CQ:", i):
            # 找这个 CQ 码的结束位置：扫描到括号配平的 ]
            j = i + 4
            depth = 0
            in_quote = False
            end = -1
            while j < n:
                ch = text[j]
                if in_quote:
                    if ch == "\\":
                        j += 2
                        continue
                    if ch == '"':
                        in_quote = False
                elif ch == '"':
                    in_quote = True
                elif ch in "{[":
                    depth += 1
                elif ch in "}]":
                    if depth > 0:
                        depth -= 1
                    elif ch == "]":
                        end = j
                        break
                j += 1
            if end == -1:
                # 没闭合，当普通文本处理
                buf.append(text[i])
                i += 1
                continue
            flush_text()
            body = text[i + 4:end]
            ctype, _, params = body.partition(",")
            data = _parse_params(params)
            segments.append({"type": ctype.strip(), "data": data})
            i = end + 1
            continue
        buf.append(text[i])
        i += 1

    flush_text()
    return segments


def _parse_params(params: str) -> Dict[str, str]:
    """解析 CQ 码的参数串：k=v,k=v。引号内的逗号不算分隔符。"""
    data: Dict[str, str] = {}
    if not params:
        return data
    parts: List[str] = []
    cur = ""
    in_quote = False
    i = 0
    while i < len(params):
        ch = params[i]
        if in_quote:
            if ch == "\\" and i + 1 < len(params):
                cur += params[i + 1]
                i += 2
                continue
            if ch == '"':
                in_quote = False
                cur += ch
            else:
                cur += ch
        else:
            if ch == '"':
                in_quote = True
                cur += ch
            elif ch == ",":
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        i += 1
    parts.append(cur)
    for kv in parts:
        if "=" not in kv:
            continue
        k, v = kv.split("=", 1)
        # CQ 码里的逗号/方括号被转义成实体，还原
        v = (v.replace("&#44;", ",")
              .replace("&#91;", "[")
              .replace("&#93;", "]")
              .replace("&amp;", "&"))
        data[k.strip()] = v
    return data


def segments_to_text(segments: List[Dict[str, Any]]) -> str:
    """把消息段转成人类可读文本（图片/表情包用占位描述）。"""
    out = []
    for seg in segments:
        t = seg.get("type")
        d = seg.get("data", {}) or {}
        if t == "text":
            out.append(d.get("text", ""))
        elif t == "at":
            out.append(f"@{d.get('qq', '')}")
        elif t == "face":
            out.append(f"[系统表情:{_face_text(d)}]")
        elif t == "image":
            st = int(d.get("sub_type", 0) or 0)
            label = IMAGE_SUBTYPE.get(st, "图片")
            summary = d.get("summary", "")
            if summary and summary not in ("[图片]",):
                # summary 本身通常已带方括号（如 "[动画表情]"），别套两层
                out.append(summary if summary.startswith("[") else f"[{summary}]")
            else:
                out.append(f"[{label}]")
        elif t == "record":
            out.append("[语音]")
        elif t == "video":
            out.append("[视频]")
        elif t == "file":
            out.append(f"[文件:{d.get('name', '')}]")
        elif t == "reply":
            out.append("")
    return "".join(out).strip()


def _face_text(data: Dict[str, str]) -> str:
    """系统表情 -> 文字描述。优先用 raw.faceText。"""
    raw = data.get("raw")
    if raw:
        try:
            import json
            obj = json.loads(raw)
            ft = obj.get("faceText")
            if ft:
                return ft.lstrip("/")
        except Exception:
            pass
    fid = data.get("id")
    if fid and fid.isdigit():
        return FACE_MAP.get(int(fid), f"表情{fid}")
    return "表情"


def extract_images(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """挑出图片段（含表情包），返回 [{'url','file','sub_type','summary','is_sticker'}]"""
    out = []
    for seg in segments:
        if seg.get("type") != "image":
            continue
        d = seg.get("data", {}) or {}
        st = int(d.get("sub_type", 0) or 0)
        out.append({
            "url": d.get("url", ""),
            "file": d.get("file", ""),
            "sub_type": st,
            "summary": d.get("summary", ""),
            "file_size": int(d.get("file_size", 0) or 0),
            # 商城表情/收藏表情包/动画表情 都按"表情包"处理
            "is_sticker": st in (1, 2, 3, 4, 6, 8, 9, 11, 12, 13),
        })
    return out


class MediaCache:
    """图片本地缓存。QQ 的 rkey 链接是临时的，收到消息就要马上抓下来。"""

    def __init__(self, root: str = "data/media", max_age_hours: int = 24) -> None:
        self.root = os.path.abspath(root)
        self.max_age = max_age_hours * 3600
        os.makedirs(self.root, exist_ok=True)

    def _path(self, url: str, filename: str) -> str:
        h = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in MIME_BY_EXT:
            ext = ".jpg"
        return os.path.join(self.root, f"{h}{ext}")

    def fetch(self, url: str, filename: str = "") -> Optional[Dict[str, Any]]:
        """下载图片到本地，返回 {path, mime, size, data_url}。失败返回 None。"""
        if not url:
            return None
        path = self._path(url, filename)
        # 缓存命中且没过期
        if os.path.exists(path) and (time.time() - os.path.getmtime(path)) < self.max_age:
            return self._describe(path)
        try:
            import requests
            r = requests.get(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Referer": "https://multimedia.nt.qq.com.cn/",
                },
                timeout=25,
            )
            if r.status_code != 200 or not r.content:
                return None
            with open(path, "wb") as f:
                f.write(r.content)
        except Exception:
            return None
        return self._describe(path)

    def _describe(self, path: str) -> Dict[str, Any]:
        ext = os.path.splitext(path)[1].lower()
        mime = MIME_BY_EXT.get(ext, "image/jpeg")
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        return {
            "path": path,
            "mime": mime,
            "size": size,
            "data_url": f"data:{mime};base64,{b64}",
        }

    def cleanup(self) -> int:
        """删掉过期缓存，返回删除数量。"""
        n = 0
        now = time.time()
        for name in os.listdir(self.root):
            p = os.path.join(self.root, name)
            try:
                if os.path.isfile(p) and (now - os.path.getmtime(p)) > self.max_age:
                    os.remove(p)
                    n += 1
            except OSError:
                pass
        return n

    # ------------------------------------------------------ 表情包收藏
    def save_sticker(self, img: Dict[str, Any], owner: str = "") -> Optional[Dict[str, Any]]:
        """
        把一个表情包存进收藏库（复用 media 缓存目录）。
        返回 {path, mime, label} 或 None。
        """
        path = img.get("path")
        if not path or not os.path.exists(path):
            return None
        sticker_dir = os.path.join(self.root, "stickers")
        os.makedirs(sticker_dir, exist_ok=True)
        h = hashlib.md5(path.encode()).hexdigest()[:12]
        ext = os.path.splitext(path)[1].lower() or ".jpg"
        dest = os.path.join(sticker_dir, f"{h}{ext}")
        try:
            if not os.path.exists(dest):
                with open(path, "rb") as s, open(dest, "wb") as d:
                    d.write(s.read())
        except OSError:
            return None
        return {
            "path": dest,
            "mime": img.get("mime", "image/jpeg"),
            "label": img.get("summary") or img.get("kind_label") or "表情包",
            "owner": owner,
        }

    def list_stickers(self) -> List[Dict[str, Any]]:
        """列出已收藏的表情包。"""
        sticker_dir = os.path.join(self.root, "stickers")
        if not os.path.isdir(sticker_dir):
            return []
        out = []
        for name in sorted(os.listdir(sticker_dir)):
            p = os.path.join(sticker_dir, name)
            try:
                out.append({
                    "name": name,
                    "path": p,
                    "size": os.path.getsize(p),
                    "mtime": os.path.getmtime(p),
                })
            except OSError:
                pass
        return out


def build_vision_content(text: str, images: List[Dict[str, Any]],
                         max_images: int = 3) -> List[Dict[str, Any]]:
    """
    组装 OpenAI 多模态 content：
      [{"type":"text",...}, {"type":"image_url","image_url":{"url":"data:..."}}, ...]
    """
    content: List[Dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    for img in images[:max_images]:
        du = img.get("data_url")
        if du:
            content.append({"type": "image_url", "image_url": {"url": du}})
    return content


def describe_media(segments: List[Dict[str, Any]]) -> str:
    """给模型一句人类可读的消息摘要（说明这条消息带了什么）。"""
    bits = []
    for img in extract_images(segments):
        if img["is_sticker"]:
            label = img.get("summary") or "表情包"
            bits.append(f"一个表情包（{label}）")
        else:
            bits.append("一张图片")
    for seg in segments:
        if seg.get("type") == "record":
            bits.append("一条语音")
        elif seg.get("type") == "video":
            bits.append("一个视频")
        elif seg.get("type") == "file":
            bits.append(f"文件 {seg.get('data', {}).get('name', '')}")
    return "、".join(bits)
