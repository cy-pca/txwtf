function txwtf.core.zip(key, val)
   local out = {}

   -- up to the shortest length
   for i = 1,
      math.min(
	 txwtf.core.tablelength(key),
	 txwtf.core.tablelength(val)) do
      out[key[i]] = val[i]
   end

   return out
end
