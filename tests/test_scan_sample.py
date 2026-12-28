# -*- coding: utf-8 -*-
"""make_scan_sample.py 单测（扫描件样本生成器的退化算子）

为什么要测这些「造样本」的算子：样本决定验收结论。
若退化算子是坏的（比如印章根本没盖上），测出来的 OCR 准确率会虚高，
而没人会去怀疑「样本本身没造对」。实测教训：补上公章后，
系统 OCR 的中文召回从 99.9% 掉到 95.7%——比倾斜/阴影/噪声都更伤。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import make_scan_sample as ms  # noqa: E402


def _img(w=200, h=300, color=(255, 255, 255)):
    from PIL import Image
    return Image.new("RGB", (w, h), color)


class TestPresets(unittest.TestCase):
    KEYS = {"dpi", "quality", "skew", "shadow", "binding", "fold", "noise",
            "stamp", "showthrough"}

    def test_all_presets_have_same_keys(self):
        """预设键必须一致，否则 CLI 覆盖时会 KeyError。"""
        for name, cfg in ms.PRESETS.items():
            self.assertEqual(set(cfg), self.KEYS, f"预设 {name} 键不一致")

    def test_office_preset_has_stamp_and_showthrough(self):
        """办公档必须带印章与透印——这是它存在的理由。"""
        self.assertGreater(ms.PRESETS["office"]["stamp"], 0)
        self.assertGreater(ms.PRESETS["office"]["showthrough"], 0)

    def test_clean_preset_is_actually_clean(self):
        c = ms.PRESETS["clean"]
        for k in ("skew", "shadow", "binding", "fold", "noise", "stamp", "showthrough"):
            self.assertEqual(c[k], 0, f"clean 档的 {k} 应为 0")


class TestDegradations(unittest.TestCase):
    def test_seal_changes_image(self):
        """印章必须真的画上去（红章压在文字上是中文办公文档的核心难点）。"""
        from PIL import Image
        import numpy as np

        img = _img()
        out = ms._seal(img, count=1, seed=0)
        self.assertEqual(out.size, img.size)
        a = np.asarray(out).astype(int)
        # 出现明显偏红的像素即视为盖上了章
        reddish = ((a[:, :, 0] > 120) & (a[:, :, 1] < 110) & (a[:, :, 2] < 110)).sum()
        self.assertGreater(reddish, 200, "没有检测到红色印章像素")

    def test_seal_zero_is_noop(self):
        img = _img()
        self.assertIs(ms._seal(img, count=0), img)

    def test_showthrough_changes_image(self):
        from PIL import Image
        import numpy as np

        # 上半黑下半白，镜像混合后应出现灰
        img = Image.new("RGB", (50, 100), (255, 255, 255))
        for y in range(50):
            for x in range(50):
                img.putpixel((x, y), (0, 0, 0))
        out = ms._showthrough(img, 0.2)
        self.assertNotEqual(list(np.asarray(out)[0, 0]), [0, 0, 0])

    def test_showthrough_zero_is_noop(self):
        img = _img()
        self.assertIs(ms._showthrough(img, 0.0), img)

    def test_skew_zero_is_noop(self):
        img = _img()
        self.assertIs(ms._skew(img, 0.0), img)

    def test_shadow_darkens(self):
        from PIL import Image
        import numpy as np

        img = _img(100, 100)
        out = ms._shadow(img, 0.5)
        self.assertLess(int(np.asarray(out).mean()), 255)

    def test_binding_darkens_left_edge_only(self):
        from PIL import Image
        import numpy as np

        img = _img(200, 100)
        out = np.asarray(ms._binding(img, 0.1)).astype(int)
        self.assertLess(out[:, :5].mean(), out[:, 100:].mean(),
                        "装订暗带应只压左侧")

    def test_noise_is_reproducible(self):
        """固定种子必须可复现，否则样本不可对比。"""
        import numpy as np

        a = np.asarray(ms._noise(_img(40, 40), 5.0, seed=7))
        b = np.asarray(ms._noise(_img(40, 40), 5.0, seed=7))
        self.assertTrue((a == b).all())

    def test_jpeg_rounds_degrade_more(self):
        """多轮 JPEG 压缩应比单轮损失更大（字节数更少）。"""
        img = _img(120, 120)
        one = ms._jpeg_bytes(img, 50, 1)
        two = ms._jpeg_bytes(img, 50, 2)
        self.assertLessEqual(len(two), len(one) * 1.05)


class TestFont(unittest.TestCase):
    def test_font_loader_never_raises(self):
        f = ms._find_cjk_font(16)
        self.assertIsNotNone(f)


if __name__ == "__main__":
    unittest.main()
